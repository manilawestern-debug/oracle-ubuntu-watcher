import os
import time
import threading
import requests
import oci
from flask import Flask

app = Flask(__name__)

# --- CONFIGURATION MULA SA RENDER ENV VARS ---
CONFIG = {
    "user": os.environ.get("OCI_USER"),
    "fingerprint": os.environ.get("OCI_FINGERPRINT"),
    "tenancy": os.environ.get("OCI_TENANCY"),
    "region": os.environ.get("OCI_REGION", "ap-singapore-1"),
    "key_content": os.environ.get("OCI_KEY_CONTENT", "").replace("\\n", "\n"),
}

COMPARTMENT_ID = os.environ.get("OCI_COMPARTMENT_ID")
SUBNET_ID = os.environ.get("OCI_SUBNET_ID")
SSH_PUBLIC_KEY = os.environ.get("OCI_SSH_PUBLIC_KEY")
AVAILABILITY_DOMAINS = [
    ad.strip()
    for ad in os.environ.get("OCI_ADS", "gxjl:AP-SINGAPORE-1-AD-1").split(",")
    if ad.strip()
]

# Instance Specs: Always Free Ampere ARM (1 OCPU, 6 GB RAM, Shielded)
SHAPE = os.environ.get("OCI_SHAPE", "VM.Standard.A1.Flex")
OCPUS = float(os.environ.get("OCI_OCPUS", "1"))
MEMORY_GB = float(os.environ.get("OCI_MEMORY_GB", "6"))
BOOT_VOLUME_GB = int(os.environ.get("OCI_BOOT_VOLUME_GB", "50"))

# Notifications
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

RETRY_INTERVAL = int(os.environ.get("RETRY_INTERVAL", "60"))
status_log = "Starting OCI capacity watcher (Ubuntu 24.04 / 1 OCPU / 6GB RAM / Shielded)..."

def notify(message):
    print(message, flush=True)
    if DISCORD_WEBHOOK:
        try:
            requests.post(DISCORD_WEBHOOK, json={"content": message}, timeout=10)
        except Exception as e:
            print(f"Discord notify error: {e}", flush=True)
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        try:
            url = f"https://telegram.org{TELEGRAM_BOT_TOKEN}/sendMessage"
            requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": message}, timeout=10)
        except Exception as e:
            print(f"Telegram notify error: {e}", flush=True)

def get_latest_ubuntu_image(compute_client):
    custom_id = os.environ.get("OCI_IMAGE_ID", "").strip()
    if custom_id:
        return custom_id
    images = compute_client.list_images(
        compartment_id=COMPARTMENT_ID,
        operating_system="Canonical Ubuntu",
        operating_system_version="24.04",
        shape=SHAPE,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    for img in images:
        if "Minimal" not in img.display_name:
            return img.id
    return images[0].id

def create_instance_loop():
    global status_log
    compute_client = oci.core.ComputeClient(CONFIG)
    attempt = 0

    try:
        image_id = get_latest_ubuntu_image(compute_client)
        status_log = f"Nahanap ang latest Ubuntu 24.04 image: {image_id}"
        print(status_log, flush=True)
    except Exception as e:
        status_log = f"Error sa pagkuha ng Ubuntu image: {str(e)}"
        print(status_log, flush=True)
        return

    while True:
        for ad in AVAILABILITY_DOMAINS:
            attempt += 1
            try:
                details = oci.core.models.LaunchInstanceDetails(
                    availability_domain=ad,
                    compartment_id=COMPARTMENT_ID,
                    display_name="Ubuntu-2404-Free-VM",
                    shape=SHAPE,
                    shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                        ocpus=OCPUS,
                        memory_in_gbs=MEMORY_GB,
                    ),
                    platform_config=oci.core.models.LaunchInstancePlatformConfig(
                        type="GENERIC_BM",
                        is_secure_boot_enabled=True,
                        is_trusted_platform_module_enabled=True,
                        is_measured_boot_enabled=True,
                    ),
                    source_details=oci.core.models.InstanceSourceViaImageDetails(
                        source_type="image",
                        image_id=image_id,
                        boot_volume_size_in_gbs=BOOT_VOLUME_GB,
                    ),
                    create_vnic_details=oci.core.models.CreateVnicDetails(
                        subnet_id=SUBNET_ID,
                        assign_public_ip=True,
                    ),
                    metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
                )

                response = compute_client.launch_instance(details)
                instance_id = response.data.id
                success_msg = (
                    f"SUCCESS! Nakuha na ang Oracle Ubuntu 24.04 VM (1 OCPU / 6GB RAM) sa {ad}!\n"
                    f"Instance ID: {instance_id}\n"
                    f"Puwede mo nang i-stop ang Render service."
                )
                status_log = success_msg
                notify(success_msg)
                return

            except oci.exceptions.ServiceError as e:
                if "Out of host capacity" in str(e.message) or e.status == 500:
                    status_log = f"[Attempt {attempt}] Full capacity pa sa {ad}. Susubok ulit..."
                    print(status_log, flush=True)
                elif e.status == 429:
                    status_log = f"[Attempt {attempt}] Rate limited (429). Magpapahinga ng 2 minuto..."
                    print(status_log, flush=True)
                    time.sleep(120)
                else:
                    status_log = f"[Attempt {attempt}] OCI Error ({e.status}): {e.message}"
                    print(status_log, flush=True)
            except Exception as e:
                status_log = f"[Attempt {attempt}] Unexpected Error: {str(e)}"
                print(status_log, flush=True)

            time.sleep(RETRY_INTERVAL)

@app.route("/")
@app.route("/health")
def health():
    return {"status": "running", "last_update": status_log}, 200

if __name__ == "__main__":
    worker = threading.Thread(target=create_instance_loop, daemon=True)
    worker.start()
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
