import configparser
import itertools
import json
import logging
import os
import smtplib
import sys
import time
import uuid
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Union

import oci
import paramiko
from dotenv import load_dotenv
import requests
from launch_diagnostics import collect_snapshot, request_summary, should_collect
from retry_status import (
    adjust_wait_after_error,
    ensure_wait_state,
    mark_arm_instance,
    record_attempt,
)

# Load environment variables from .env file
load_dotenv('oci.env')

ARM_SHAPE = "VM.Standard.A1.Flex"
E2_MICRO_SHAPE = "VM.Standard.E2.1.Micro"
DEFINITIVE_LAUNCH_FAILURE_CODES = {
    "notauthenticated",
    "unauthorized",
    "notauthorizedornotfound",
    "invalidparameter",
    "invalidshapeconfig",
}

# Access loaded environment variables and strip white spaces
OCI_CONFIG = os.getenv("OCI_CONFIG", "").strip()
OCT_FREE_AD = os.getenv("OCT_FREE_AD", "").strip()
DISPLAY_NAME = os.getenv("DISPLAY_NAME", "").strip()
WAIT_TIME = int(os.getenv("REQUEST_WAIT_TIME_SECS", "0").strip())
SSH_AUTHORIZED_KEYS_FILE = os.getenv("SSH_AUTHORIZED_KEYS_FILE", "").strip()
OCI_IMAGE_ID = os.getenv("OCI_IMAGE_ID", None).strip() if os.getenv("OCI_IMAGE_ID") else None
OCI_COMPUTE_SHAPE = os.getenv("OCI_COMPUTE_SHAPE", ARM_SHAPE).strip()
OCPUS = float(os.getenv("OCPUS", "2").strip())
MEMORY_GB = float(os.getenv("MEMORY_GB", "12").strip())
SECOND_MICRO_INSTANCE = os.getenv("SECOND_MICRO_INSTANCE", 'False').strip().lower() == 'true'
OCI_SUBNET_ID = os.getenv("OCI_SUBNET_ID", None).strip() if os.getenv("OCI_SUBNET_ID") else None
OCI_COMPARTMENT_ID = os.getenv("OCI_COMPARTMENT_ID", None).strip() if os.getenv("OCI_COMPARTMENT_ID") else None
OCI_AVAILABILITY_DOMAIN = os.getenv("OCI_AVAILABILITY_DOMAIN", None).strip() if os.getenv("OCI_AVAILABILITY_DOMAIN") else None
OCI_BOOT_VOLUME_ID = os.getenv("OCI_BOOT_VOLUME_ID", None).strip() if os.getenv("OCI_BOOT_VOLUME_ID") else None
PRIVATE_IP = os.getenv("PRIVATE_IP", None).strip() if os.getenv("PRIVATE_IP") else None
HOSTNAME_LABEL = os.getenv("HOSTNAME_LABEL", None).strip() if os.getenv("HOSTNAME_LABEL") else None
ASSIGN_PRIVATE_DNS_RECORD = os.getenv("ASSIGN_PRIVATE_DNS_RECORD", "true").strip()
ASSIGN_IPV6_IP = os.getenv("ASSIGN_IPV6_IP", "false").strip()
OPERATING_SYSTEM = os.getenv("OPERATING_SYSTEM", "").strip()
OS_VERSION = os.getenv("OS_VERSION", "").strip()
ASSIGN_PUBLIC_IP = os.getenv("ASSIGN_PUBLIC_IP", "false").strip()
BOOT_VOLUME_SIZE = os.getenv("BOOT_VOLUME_SIZE", "50").strip()
NOTIFY_EMAIL = os.getenv("NOTIFY_EMAIL", 'False').strip().lower() == 'true'
EMAIL = os.getenv("EMAIL", "").strip()
EMAIL_PASSWORD = os.getenv("EMAIL_PASSWORD", "").strip()
DISCORD_WEBHOOK = os.getenv("DISCORD_WEBHOOK", "").strip()
RETRY_STATUS_FILE = Path(os.getenv("RETRY_STATUS_FILE", "retry-status.json")).resolve()

# Initialize (or reuse) the adaptive polling-interval state. Starts at
# REQUEST_WAIT_TIME_SECS and is auto-tuned up/down at runtime based on the
# mix of TooManyRequests vs other retryable OCI errors (see handle_errors).
ensure_wait_state(RETRY_STATUS_FILE, WAIT_TIME)

# Read the configuration from oci_config file
config = configparser.ConfigParser()
try:
    config.read(OCI_CONFIG)
    OCI_USER_ID = config.get('DEFAULT', 'user')
    if OCI_COMPUTE_SHAPE not in (ARM_SHAPE, E2_MICRO_SHAPE):
        raise ValueError(f"{OCI_COMPUTE_SHAPE} is not an acceptable shape")
    env_has_spaces = any(isinstance(confg_var, str) and " " in confg_var
                        for confg_var in [OCI_CONFIG, OCT_FREE_AD,WAIT_TIME,
                                SSH_AUTHORIZED_KEYS_FILE, OCI_IMAGE_ID, 
                                OCI_COMPUTE_SHAPE, SECOND_MICRO_INSTANCE, 
                                OCI_SUBNET_ID, OS_VERSION, NOTIFY_EMAIL,EMAIL,
                                EMAIL_PASSWORD, DISCORD_WEBHOOK]
                        )
    config_has_spaces = any(' ' in value for section in config.sections() 
                            for _, value in config.items(section))
    if env_has_spaces:
        raise ValueError("oci.env has spaces in values which is not acceptable")
    if config_has_spaces:
        raise ValueError("oci_config has spaces in values which is not acceptable")        

except configparser.Error as e:
    with open("ERROR_IN_CONFIG.log", "w", encoding='utf-8') as file:
        file.write(str(e))

    print(f"Error reading the configuration file: {e}")

# Set up logging
logging.basicConfig(
    filename="setup_and_info.log",
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logging_step5 = logging.getLogger("launch_instance")
logging_step5.setLevel(logging.INFO)
fh = logging.FileHandler("launch_instance.log")
fh.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
logging_step5.addHandler(fh)

# Set up OCI Config and Clients
oci_config_path = OCI_CONFIG if OCI_CONFIG else "~/.oci/config"
config = oci.config.from_file(oci_config_path)
iam_client = oci.identity.IdentityClient(config)
network_client = oci.core.VirtualNetworkClient(config)
compute_client = oci.core.ComputeClient(config)

IMAGE_LIST_KEYS = [
    "lifecycle_state",
    "display_name",
    "id",
    "operating_system",
    "operating_system_version",
    "size_in_mbs",
    "time_created",
]


def write_into_file(file_path, data):
    """Write data into a file.

    Args:
        file_path (str): The path of the file.
        data (str): The data to be written into the file.
    """
    with open(file_path, mode="a", encoding="utf-8") as file_writer:
        file_writer.write(data)


def send_email(subject, body, email, password):
    """Send an HTML email using the SMTP protocol.

    Args:
        subject (str): The subject of the email.
        body (str): The HTML body/content of the email.
        email (str): The sender's email address.
        password (str): The sender's email password or app-specific password.

    Raises:
        smtplib.SMTPException: If an error occurs during the SMTP communication.
    """
    # Set up the MIME
    message = MIMEMultipart()
    message["Subject"] = subject
    message["From"] = email
    message["To"] = email

    # Attach HTML content to the email
    html_body = MIMEText(body, "html")
    message.attach(html_body)

    # Connect to the SMTP server
    with smtplib.SMTP("smtp.gmail.com", 587) as server:
        try:
            # Start TLS for security
            server.starttls()
            # Login to the server
            server.login(email, password)
            # Send the email
            server.sendmail(email, email, message.as_string())
        except smtplib.SMTPException as mail_err:
            # Handle SMTP exceptions (e.g., authentication failure, connection issues)
            logging.error("Error while sending email: %s", mail_err)
            raise


def list_all_instances(compartment_id):
    """Retrieve a list of all instances in the specified compartment.

    Args:
        compartment_id (str): The compartment ID.

    Returns:
        list: The list of instances returned from the OCI service.
    """
    list_instances_response = compute_client.list_instances(compartment_id=compartment_id)
    return list_instances_response.data


def generate_html_body(instance):
    """Generate HTML body for the email with instance details.

    Args:
        instance (dict): The instance dictionary returned from the OCI service.

    Returns:
        str: HTML body for the email.
    """
    # Replace placeholders with instance details
    with open('email_content.html', 'r', encoding='utf-8') as email_temp:
        html_template = email_temp.read()
    html_body = html_template.replace('&lt;INSTANCE_ID&gt;', instance.id)
    html_body = html_body.replace('&lt;DISPLAY_NAME&gt;', instance.display_name)
    html_body = html_body.replace('&lt;AD&gt;', instance.availability_domain)
    html_body = html_body.replace('&lt;SHAPE&gt;', instance.shape)
    html_body = html_body.replace('&lt;STATE&gt;', instance.lifecycle_state)

    return html_body


def create_instance_details_file_and_notify(instance, shape=ARM_SHAPE):
    """Create a file with details of instances and notify the user.

    Args:
        instance (dict): The instance dictionary returned from the OCI service.
        shape (str): shape of the instance to be created, acceptable values are
         "VM.Standard.A1.Flex", "VM.Standard.E2.1.Micro"
    """
    details = [f"Instance ID: {instance.id}",
               f"Display Name: {instance.display_name}",
               f"Availability Domain: {instance.availability_domain}",
               f"Shape: {instance.shape}",
               f"State: {instance.lifecycle_state}",
               "\n"]
    micro_body = 'TWo Micro Instances are already existing and running'
    arm_body = '\n'.join(details)
    body = arm_body if shape == ARM_SHAPE else micro_body
    write_into_file('INSTANCE_CREATED', body)
    if shape == ARM_SHAPE:
        mark_arm_instance(RETRY_STATUS_FILE, instance)

    # Generate HTML body for email
    html_body = generate_html_body(instance)

    if NOTIFY_EMAIL:
        send_email('OCI INSTANCE CREATED', html_body, EMAIL, EMAIL_PASSWORD)


def notify_on_failure(failure_msg):
    """Notifies users when the Instance Creation Failed due to an error that's
    not handled.

    Args:
        failure_msg (msg): The error message.
    """

    mail_body = (
        "The script encountered an unhandled error and exited unexpectedly.\n\n"
        "Please re-run the script by executing './setup_init.sh rerun'.\n\n"
        "And raise a issue on GitHub if its not already existing:\n"
        "https://github.com/mohankumarpaluru/oracle-freetier-instance-creation/issues\n\n"
        " And include the following error message to help us investigate and resolve the problem:\n\n"
        f"{failure_msg}"
    )
    write_into_file('UNHANDLED_ERROR.log', mail_body)
    if NOTIFY_EMAIL:
        send_email('OCI INSTANCE CREATION SCRIPT: FAILED DUE TO AN ERROR', mail_body, EMAIL, EMAIL_PASSWORD)


def check_instance_state_and_write(compartment_id, shape, states=('RUNNING', 'PROVISIONING', 'STARTING'),
                                   tries=3):
    """Check the state of instances in the specified compartment and take action when a matching instance is found.

    Args:
        compartment_id (str): The compartment ID to check for instances.
        shape (str): The shape of the instance.
        states (tuple, optional): The lifecycle states to consider. Defaults to ('RUNNING', 'PROVISIONING').
        tries(int, optional): No of reties until an instance is found. Defaults to 3.

    Returns:
        bool: True if a matching instance is found, False otherwise.
    """
    for _ in range(tries):
        instance_list = list_all_instances(compartment_id=compartment_id)
        if shape == ARM_SHAPE:
            running_arm_instance = next((instance for instance in instance_list if
                                         instance.shape == shape and instance.lifecycle_state in states), None)
            if running_arm_instance:
                create_instance_details_file_and_notify(running_arm_instance, shape)
                return True
        else:
            micro_instance_list = [instance for instance in instance_list if
                                   instance.shape == shape and instance.lifecycle_state in states]
            if len(micro_instance_list) > 1 and SECOND_MICRO_INSTANCE:
                create_instance_details_file_and_notify(micro_instance_list[-1], shape)
                return True
            if len(micro_instance_list) == 1 and not SECOND_MICRO_INSTANCE:
                create_instance_details_file_and_notify(micro_instance_list[-1], shape)
                return True       
        if tries - 1 > 0:
            time.sleep(60)

    return False


def should_check_for_created_instance_after_error(data):
    """Whether an OCI launch error could hide a successfully-created A1 VM."""
    code = str(data.get("code", "")).lower()
    status = data.get("status")
    if code in DEFINITIVE_LAUNCH_FAILURE_CODES:
        return False
    # A capacity refusal and 429 are ordinary retry failures. Generic 5xx
    # and unfamiliar errors deserve an inventory check; they are not proof
    # of either successful creation or a temporary quota reservation.
    message = str(data.get("message", "")).lower()
    return not (code == "toomanyrequests" or status == 429 or "out of host capacity" in message)


def handle_errors(command, data, log):
    """Handles errors and logs messages.

    Args:
        command (arg): The OCI command being executed.
        data (dict): The data or error information returned from the OCI service.
        log (logging.Logger): The logger instance for logging messages.

    Returns:
        bool: True if the error is temporary and the operation should be retried after a delay.
        Raises Exception for unexpected errors.
    """

    # Retry only transient capacity and service errors. Authentication and
    # configuration failures must stop instead of retrying forever.
    code = str(data.get("code", "")).lower()
    message = str(data.get("message", "")).lower()
    status = data.get("status")
    if code == "limitexceeded":
        # Preserve the existing long pause, but do not assume the quota
        # refusal is transient: its actual usage is captured separately.
        log.info(
            "LimitExceeded for %s: quota may be temporarily occupied; waiting 300s and retrying: %s",
            command,
            data,
        )
        time.sleep(300)
        return True
    retryable = (
        "capacity" in code or "capacity" in message or
        code in {"toomanyrequests", "internalerror"} or
        status in {429, 500, 502, 503, 504}
    )
    if retryable:
        log.info("Retryable OCI error for %s: %s", command, data)
        new_wait = adjust_wait_after_error(RETRY_STATUS_FILE, str(data.get("code", "")), WAIT_TIME)
        log.info("Adaptive poll interval is now %s seconds", new_wait)
        time.sleep(new_wait)
        return True

    failure_msg = '\n'.join([f'{key}: {value}' for key, value in data.items()])
    notify_on_failure(failure_msg)
    log.error("Non-retryable OCI error for %s: %s", command, data)
    return False
    raise Exception("Error: %s" % data)


def execute_oci_command(client, method, *args, **kwargs):
    """Executes an OCI command using the specified OCI client.

    Args:
        client: The OCI client instance.
        method (str): The method to call on the OCI client.
        args: Additional positional arguments to pass to the OCI client method.
        kwargs: Additional keyword arguments to pass to the OCI client method.

    Returns:
        dict: The data returned from the OCI service.

    Raises:
        Exception: Raises an exception if an unexpected error occurs.
    """
    while True:
        try:
            response = getattr(client, method)(*args, **kwargs)
            data = response.data if hasattr(response, "data") else response
            return data
        except oci.exceptions.ServiceError as srv_err:
            data = {"status": srv_err.status,
                    "code": srv_err.code,
                    "message": srv_err.message}
            handle_errors(args, data, logging_step5)


def generate_ssh_key_pair(public_key_file: Union[str, Path], private_key_file: Union[str, Path]):
    """Generates an SSH key pair and saves them to the specified files.

    Args:
        public_key_file :file to save the public key.
        private_key_file : The file to save the private key.
    """
    key = paramiko.RSAKey.generate(2048)
    key.write_private_key_file(private_key_file)
    # Save public key to file
    write_into_file(public_key_file, (f"ssh-rsa {key.get_base64()} "
                                      f"{Path(public_key_file).stem}_auto_generated"))


def read_or_generate_ssh_public_key(public_key_file: Union[str, Path]):
    """Reads the SSH public key from the file if it exists, else generates and reads it.

    Args:
        public_key_file: The file containing the public key.

    Returns:
        Union[str, Path]: The SSH public key.
    """
    public_key_path = Path(public_key_file)

    if not public_key_path.is_file():
        logging.info("SSH key doesn't exist... Generating SSH Key Pair")
        public_key_path.parent.mkdir(parents=True, exist_ok=True)
        private_key_path = public_key_path.with_name(f"{public_key_path.stem}_private")
        generate_ssh_key_pair(public_key_path, private_key_path)

    with open(public_key_path, "r", encoding="utf-8") as pub_key_file:
        ssh_public_key = pub_key_file.read()

    return ssh_public_key


def send_discord_message(message):
    """Send a message to Discord using the webhook URL if available."""
    if DISCORD_WEBHOOK:
        payload = {"content": message}
        try:
            response = requests.post(DISCORD_WEBHOOK, json=payload)
            response.raise_for_status()
        except requests.RequestException as e:
            logging.error("Failed to send Discord message: %s", e)


def launch_instance():
    """Launches an OCI Compute instance using the specified parameters.

    Raises:
        Exception: Raises an exception if an unexpected error occurs.
    """
    # Step 1 - Get tenancy and use an explicitly selected compartment when provided.
    user_info = execute_oci_command(iam_client, "get_user", OCI_USER_ID)
    oci_tenancy = user_info.compartment_id
    oci_compartment = OCI_COMPARTMENT_ID or oci_tenancy
    logging.info("OCI_COMPARTMENT configured: %s", bool(OCI_COMPARTMENT_ID))

    # Step 2 - Get AD Name
    availability_domains = execute_oci_command(iam_client,
                                               "list_availability_domains",
                                               compartment_id=oci_tenancy)
    oci_ad_name = [OCI_AVAILABILITY_DOMAIN] if OCI_AVAILABILITY_DOMAIN else [
        item.name for item in availability_domains
        if any(item.name.endswith(oct_ad) for oct_ad in OCT_FREE_AD.split(","))
    ]
    if not oci_ad_name:
        raise ValueError("No availability domain selected")
    oci_ad_names = itertools.cycle(oci_ad_name)
    logging.info("OCI_AD_NAME: %s", oci_ad_name)

    # Step 3 - Get Subnet ID
    oci_subnet_id = OCI_SUBNET_ID
    if not oci_subnet_id:
        subnets = execute_oci_command(network_client,
                                      "list_subnets",
                                      compartment_id=oci_compartment)
        oci_subnet_id = subnets[0].id
    logging.info("OCI_SUBNET_ID: %s", oci_subnet_id)

    # Step 4 - Resolve an image only when a new boot volume is requested.
    if OCI_BOOT_VOLUME_ID:
        oci_image_id = None
    elif not OCI_IMAGE_ID:
        images = execute_oci_command(
            compute_client,
            "list_images",
            compartment_id=oci_compartment,
            shape=OCI_COMPUTE_SHAPE,
        )
        shortened_images = [{key: json.loads(str(image))[key] for key in IMAGE_LIST_KEYS
                             } for image in images]
        write_into_file('images_list.json', json.dumps(shortened_images, indent=2))
        oci_image_id = next(image.id for image in images if
                            image.operating_system == OPERATING_SYSTEM and
                            image.operating_system_version == OS_VERSION)
        logging.info("OCI_IMAGE_ID: %s", oci_image_id)
    else:
        oci_image_id = OCI_IMAGE_ID

    assign_public_ip = ASSIGN_PUBLIC_IP.lower() in [ "true", "1", "y", "yes" ]
    assign_private_dns_record = ASSIGN_PRIVATE_DNS_RECORD.lower() in [ "true", "1", "y", "yes" ]
    assign_ipv6_ip = ASSIGN_IPV6_IP.lower() in [ "true", "1", "y", "yes" ]

    boot_volume_size = max(50, int(BOOT_VOLUME_SIZE))

    ssh_public_key = read_or_generate_ssh_public_key(SSH_AUTHORIZED_KEYS_FILE)

    # Step 5 - Launch Instance if it's not already exist and running
    instance_exist_flag = check_instance_state_and_write(oci_compartment, OCI_COMPUTE_SHAPE, tries=1)

    if OCI_COMPUTE_SHAPE == "VM.Standard.A1.Flex":
        if OCPUS > 2 or MEMORY_GB > 12:
            raise ValueError("A1 retry allocation exceeds the 2 OCPU / 12 GB Always Free limit")
        shape_config = oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=OCPUS, memory_in_gbs=MEMORY_GB
        )
    else:
        shape_config = oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=1, memory_in_gbs=1)

    while not instance_exist_flag:
        attempt_id = uuid.uuid4().hex
        launch_details = None
        try:
            record_attempt(RETRY_STATUS_FILE, outcome="attempting", increment_attempt=True)
            source_details = (
                oci.core.models.InstanceSourceViaBootVolumeDetails(
                    source_type="bootVolume", boot_volume_id=OCI_BOOT_VOLUME_ID
                )
                if OCI_BOOT_VOLUME_ID else
                oci.core.models.InstanceSourceViaImageDetails(
                    source_type="image",
                    image_id=oci_image_id,
                    boot_volume_size_in_gbs=boot_volume_size,
                )
            )
            launch_details = oci.core.models.LaunchInstanceDetails(
                    availability_domain=next(oci_ad_names),
                    compartment_id=oci_tenancy,
                    create_vnic_details=oci.core.models.CreateVnicDetails(
                        assign_public_ip=assign_public_ip,
                        assign_private_dns_record=assign_private_dns_record,
                        assign_ipv6_ip=assign_ipv6_ip,
                        display_name=DISPLAY_NAME,
                        private_ip=PRIVATE_IP,
                        hostname_label=HOSTNAME_LABEL,
                        subnet_id=oci_subnet_id,
                    ),
                    display_name=DISPLAY_NAME,
                    shape=OCI_COMPUTE_SHAPE,
                    availability_config=oci.core.models.LaunchInstanceAvailabilityConfigDetails(
                        recovery_action="RESTORE_INSTANCE"
                    ),
                    instance_options=oci.core.models.InstanceOptions(
                        are_legacy_imds_endpoints_disabled=False
                    ),
                    shape_config=shape_config,
                    source_details=source_details,
                    metadata={
                        "ssh_authorized_keys": ssh_public_key},
                )
            launch_instance_response = compute_client.launch_instance(
                launch_instance_details=launch_details,
                opc_request_id=attempt_id,
            )
            if launch_instance_response.status == 200:
                record_attempt(
                    RETRY_STATUS_FILE,
                    outcome="success",
                    message="OCI accepted the instance launch request.",
                    increment_success=True,
                )
                logging_step5.info(
                    "Command: launch_instance\nOutput: %s", launch_instance_response
                )
                instance_exist_flag = check_instance_state_and_write(oci_tenancy, OCI_COMPUTE_SHAPE)

        except oci.exceptions.ServiceError as srv_err:
            record_attempt(
                RETRY_STATUS_FILE,
                outcome="failure",
                message=f"{srv_err.code}: {srv_err.message}",
                increment_failure=True,
                error_code=srv_err.code or "Unknown",
            )
            data = {
                "status": srv_err.status,
                "code": srv_err.code,
                "message": srv_err.message,
                "opc_request_id": (getattr(srv_err, "headers", None) or {}).get("opc-request-id"),
                "client_request_id": attempt_id,
            }
            logging_step5.info("Launch attempt %s failed: %s", attempt_id, data)
            if launch_details is not None and should_collect(data):
                try:
                    evidence = collect_snapshot(config, request_summary(launch_details), data, attempt_id)
                    if evidence:
                        logging_step5.info("OCI diagnostic snapshot saved: %s", evidence)
                except Exception as diagnostic_error:
                    # Evidence collection must never stop the retry worker.
                    logging_step5.warning("OCI diagnostic collection failed: %s", type(diagnostic_error).__name__)
            if should_check_for_created_instance_after_error(data):
                logging_step5.info(
                    "Ambiguous OCI launch error; checking whether an A1 instance was created: %s",
                    data,
                )
                try:
                    instance_exist_flag = check_instance_state_and_write(
                        oci_tenancy, OCI_COMPUTE_SHAPE, tries=1
                    )
                except oci.exceptions.ServiceError as check_err:
                    logging_step5.warning(
                        "Could not verify A1 inventory after ambiguous launch error: %s",
                        check_err,
                    )
                else:
                    if instance_exist_flag:
                        logging_step5.info("A1 instance found after %s; exiting retry worker", srv_err.code)
                        sys.exit()
                    logging_step5.info("No A1 instance found; proceeding with retries")
            if not handle_errors("launch_instance", data, logging_step5):
                raise


if __name__ == "__main__":
    send_discord_message("🚀 OCI Instance Creation Script: Starting up! Let's create some cloud magic!")
    try:
        launch_instance()
        send_discord_message("🎉 Success! OCI Instance has been created. Time to celebrate!")
    except Exception as e:
        error_message = f"😱 Oops! Something went wrong with the OCI Instance Creation Script:\n{str(e)}"
        send_discord_message(error_message)
        raise


