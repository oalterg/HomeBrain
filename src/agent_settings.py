"""Everything the dashboard can show or change, for the agent's
homebrain.settings tool.

Each entry runs the dashboard's own route as a signed-in owner, so validation
and side effects are the same as a click. Add a line here with every new
dashboard route: scripts/e2e/agent_settings.py fails when one is missing.
"""
import re
from urllib.parse import quote

_MEMBER = {"user": "sign-in name from household_members"}
_FOR = {"person": "a member's sign-in name, when it is for their agent and not for you"}
_AWAY = " You stop working while it runs, so tell the owner before you call it."

# name: (method, dashboard route, what it does, {value: what goes in it})
SETTINGS = {
    # People
    "telegram_status": ("GET", "/api/channels/status", "How people reach you: Telegram bot and email.", {}),
    "telegram_bot_set": ("POST", "/api/channels/telegram/add", "Connect a Telegram bot, or replace the current one.",
                         {"token": "bot token from @BotFather",
                          "start": "only for the second call, when the first one returned a link"}),
    "telegram_bot_remove": ("POST", "/api/channels/telegram/remove", "Disconnect the Telegram bot. Ends every Telegram chat with you.", {}),
    "household_members": ("GET", "/api/household/members", "Everyone with an account, and which services they have.", {}),
    "household_member": ("GET", "/api/household/members/{user}", "One person's devices, storage and quota.", _MEMBER),
    "household_member_add": ("POST", "/api/household/members", "Create a person's account. Returns their password and the addresses to sign in at.",
                             {"name": "display name", "user": "sign-in name, optional",
                              "services": 'list of "files", "vault", "home" (Home Assistant); files is always on'}),
    "household_member_services": ("POST", "/api/household/members/{user}/services", "Give a person the vault or Home Assistant too.",
                                  {**_MEMBER, "services": 'list of "vault", "home"', "password": "their Files password, only if asked for"}),
    "household_assistant_add": ("POST", "/api/household/members/{user}/assistant",
                                "Give a person their own assistant on Telegram, with their files. They need an account first.",
                                {**_MEMBER, "code": "the pairing code the bot sent them",
                                 "owner": "true instead of a code, if the owner is this person: you get their files yourself"}),
    "household_assistant_remove": ("DELETE", "/api/household/members/{user}/assistant",
                                   "End a person's chat with their assistant. Its notes stay until the person is removed.", _MEMBER),
    "household_member_password": ("POST", "/api/household/members/{user}/password", "Give a person a new password for all their services. Returns it.", _MEMBER),
    "household_member_quota": ("POST", "/api/household/members/{user}/quota", "Limit a person's storage.", {**_MEMBER, "quota": '"200 GB" or "none"'}),
    "household_device_remove": ("DELETE", "/api/household/members/{user}/devices/{token_id}", "Sign one of a person's devices out.",
                                {**_MEMBER, "token_id": "device id from household_member"}),
    "household_member_remove": ("DELETE", "/api/household/members/{user}", "Delete a person's accounts, files and assistant.",
                                {**_MEMBER, "services": 'list of "files", "vault", "home"; all when left out'}),
    "owner_vault": ("GET", "/api/household/owner/vault", "The owner's vault account.", {}),
    "owner_vault_set": ("POST", "/api/household/owner/vault", "Create, link or check the owner's vault.",
                        {"action": '"create", "link" or "verify"', "id": "for link", "password": "for link", "managed": "for link, true or false"}),
    "camera_ftp_users": ("GET", "/api/ftp/users", "FTP logins that cameras upload with.", {}),
    "camera_ftp_add": ("POST", "/api/ftp/setup", "Create an FTP login for a camera.",
                       {"nc_user": "whose files", "ftp_user": "letters and digits", "ftp_pass": "password"}),
    "camera_ftp_remove": ("POST", "/api/ftp/delete", "Delete an FTP login.", {"ftp_user": "login"}),

    # Accounts you work with
    "email_create": ("POST", "/api/integrations/email/create",
                     "Get an email address of your own. Only when the owner wants one: AgentMail, a US "
                     "company, gets their address and can read your mail, so tell them that first. "
                     "It emails them a 6-digit code: ask them for it, then email_create_confirm.",
                     {"owner_email": "the owner's own address; the saved one when left out", **_FOR}),
    "email_create_confirm": ("POST", "/api/integrations/email/create/confirm",
                             "Finish that. The owner can then write to you by email.", {"code": "the 6 digits", **_FOR}),
    "email_add": ("POST", "/api/integrations/email/add",
                  "Connect a mailbox, or give it its new password. For each Gmail of the owner, user and password are enough. The password is an app "
                  "password: they turn on 2-Step Verification, make it at myaccount.google.com/apppasswords, and "
                  "send it to you.",
                  {"name": "label", "user": "address", "password": "app password", "imap_host": "", "imap_port": "993",
                   "smtp_host": "", "smtp_port": "587", "agent_mailbox": "true if it is your own mailbox, false if it is the owner's", **_FOR}),
    "email_remove": ("POST", "/api/integrations/email/remove", "Disconnect a mailbox.", {"name": "label", **_FOR}),
    "email_send_direct": ("POST", "/api/integrations/email/send-direct-toggle", "Whether email.send_direct may send to anyone, or only drafts are made.",
                          {"enabled": "true or false", **_FOR}),
    "email_agent_mailbox": ("POST", "/api/integrations/email/agent-mailbox", "Mark a mailbox as yours or not.",
                            {"name": "label", "agent_mailbox": "true or false"}),
    "email_owner": ("POST", "/api/integrations/email/owner", "The owner's address, for alerts and email.send_owner. Sends a test mail.", {"owner_email": "address"}),
    "email_to_agent": ("POST", "/api/channels/email", "Who may write to you by email.",
                       {"enabled": "true or false", "allow_from": "list of addresses"}),
    "ha_account_add": ("POST", "/api/integrations/homeassistant/add", "Connect another Home Assistant.",
                       {"name": "label", "base_url": "", "token": "long-lived access token"}),
    "ha_account_remove": ("POST", "/api/integrations/homeassistant/remove", "Disconnect a Home Assistant.", {"name": "label"}),
    "nc_users": ("GET", "/api/integrations/nextcloud/local_users", "Nextcloud users on this box, and which are connected to you.", {}),
    "nc_account_add_local": ("POST", "/api/integrations/nextcloud/add_local", "Connect a Nextcloud user of this box.",
                             {"user": "admin when left out", "password": "not needed for admin"}),
    "nc_account_add": ("POST", "/api/integrations/nextcloud/add", "Connect a Nextcloud elsewhere.",
                       {"name": "label", "base_url": "", "user": "", "token": "app password"}),
    "nc_account_remove": ("POST", "/api/integrations/nextcloud/remove", "Disconnect a Nextcloud.", {"name": "label"}),
    "integrations_repair": ("POST", "/api/integrations/reconcile", "Connect all your HomeBrain tools again.", {}),
    "email_test": ("POST", "/api/integrations/email/test", "Check that your email tools answer.", {}),
    "ha_test": ("POST", "/api/integrations/homeassistant/test", "Check that your Home Assistant tools answer.", {}),
    "nc_test": ("POST", "/api/integrations/nextcloud/test", "Check that your Nextcloud tools answer.", {}),
    "vault_test": ("POST", "/api/integrations/vault/test", "Check that your vault tools answer.", {}),
    "vault_status": ("GET", "/api/vault/mcp/status", "Whether you can read the vault.", {}),
    "vault_unlock": ("POST", "/api/vault/mcp/unlock", "Unlock the vault for you.", {"master_password": "", "email": "vault account, optional"}),
    "vault_lock": ("POST", "/api/vault/mcp/lock", "Lock the vault again.", {}),
    "vault_connect": ("POST", "/api/vault/mcp/wire-up", "Give you the vault tools.", {}),
    "vault_disconnect": ("POST", "/api/vault/mcp/unwire", "Take the vault tools away from you.", {}),
    "vault_first_account": ("POST", "/api/vault/bootstrap", "Create the first vault account on a box that has none.", {"email": ""}),
    "encrypted_folder": ("GET", "/api/vault/docs/status", "The end-to-end encrypted documents folder.", {}),
    "encrypted_folder_create": ("POST", "/api/vault/docs/setup", "Create that folder.", {}),

    # Backups and drives
    "backup_offsite": ("GET", "/api/backup/offsite", "Where off-site copies go.", {}),
    "backup_offsite_set": ("POST", "/api/backup/offsite", "Set up off-site copies. Send every value, not just the changed one.",
                           {"enabled": "true or false", "type": '"sftp", "webdav" or "s3"', "host": "", "user": "",
                            "pass": "kept when left out", "path": "", "keep": "1 to 8 copies"}),
    "backup_offsite_test": ("POST", "/api/backup/offsite/test", "Test the off-site connection.", {}),
    "backup_offsite_status": ("GET", "/api/backup/offsite/status", "Progress and age of the off-site copy.", {}),
    "backup_replica": ("GET", "/api/backup/replica", "Whether another HomeBrain may store its backups here.", {}),
    "backup_replica_set": ("POST", "/api/backup/replica", "Allow or stop that. Enabling returns the login for the other box.",
                           {"action": '"enable" or "disable"'}),
    "backup_internal": ("POST", "/api/backup/internal", "Keep backups on the box's own disk when it has no backup drive.", {"enabled": "true or false"}),
    "backup_agent_data": ("POST", "/api/backup/openclaw-settings", "What of your own data goes into backups.",
                          {"include_workspace": "true or false", "exclude_caches": "true or false"}),
    "backups": ("GET", "/api/backups/list", "Archives on this box.", {}),
    "backups_offsite": ("GET", "/api/backups/offsite/list", "Archives off-site.", {}),
    "backups_find": ("POST", "/api/backups/local/scan", "Look for archives on the connected drives.", {}),
    "backup_restore": ("POST", "/api/restore", "Replace everything on this box with a backup." + _AWAY,
                       {"filename": "from backups or backups_offsite", "source": '"local" or "offsite"',
                        "passphrase": "the master password it was made with, if not today's"}),
    "drives": ("GET", "/api/drives", "Connected drives.", {}),
    "drive_use_for_backup": ("POST", "/api/drives/mount", "Use a drive for backups, keeping what is on it.", {"path": "from drives"}),
    "drive_format": ("POST", "/api/drives/format", "Erase a drive and use it for backups.", {"path": "from drives"}),
    "files_move": ("POST", "/api/drives/nextcloud-data", "Move everyone's files to another drive, or back to the box.",
                   {"path": "from drives", "internal": "true to move back"}),

    # Remote access and network
    "remote_access": ("GET", "/api/mesh/status", "Tailscale: the box's away-from-home name, state and apps.", {}),
    "remote_access_people": ("GET", "/api/mesh/household", "Who else is on the private network.", {}),
    "remote_access_connect": ("POST", "/api/mesh/connect", "Get a sign-in link for the owner to open.", {}),
    "remote_access_publish": ("POST", "/api/mesh/publish", "Make the apps reachable away from home, once signed in.", {}),
    "remote_access_resume": ("POST", "/api/mesh/resume", "Continue as the device a restored backup came from.", {}),
    "remote_access_lock": ("POST", "/api/mesh/lock", "Require this box's signature for new devices.", {}),
    "remote_access_sign": ("POST", "/api/mesh/sign", "Sign a new device.", {"nodekey": "from remote_access"}),
    "remote_access_deny": ("POST", "/api/mesh/deny", "Turn down a new device. It stays blocked.", {"nodekey": "from remote_access"}),
    "remote_access_off": ("POST", "/api/mesh/disconnect", "Turn remote access off.", {}),
    "network": ("GET", "/api/network/info", "IP address, gateway, and a free static address.", {}),
    "network_static": ("POST", "/api/network/pin", "Set a static address. It reverts by itself unless you then call network_confirm.",
                       {"ip": "", "gateway": "", "prefix": "24", "dns": "the gateway when left out", "revert": "seconds, 180"}),
    "network_confirm": ("POST", "/api/network/confirm", "Keep the new address, once the owner reaches the box there.", {}),
    "network_dhcp": ("POST", "/api/network/dhcp", "Get the address from the router again.", {}),

    # The box
    "update_check": ("GET", "/api/manager/check_update", "Whether a HomeBrain update is out.", {"channel": '"stable" or "beta"'}),
    "update_install": ("POST", "/api/manager/update", "Update HomeBrain, OpenClaw included." + _AWAY, {"channel": '"stable" or "beta"'}),
    "os_update": ("POST", "/api/upgrade", "Install operating system updates.", {}),
    "reboot": ("POST", "/api/system/reboot", "Restart the box." + _AWAY, {}),
    "power_off": ("POST", "/api/system/poweroff", "Shut the box down. Somebody has to switch it on again." + _AWAY, {}),
    "briefing": ("GET", "/api/system/briefing", "Briefing settings, destinations and recent proactive decisions and messages.", {}),
    "briefing_set": ("POST", "/api/system/briefing", "Replace briefing settings. Read briefing first and keep all fields the owner did not change.",
                     {"enabled": "boolean", "destination": "from briefing", "timezone": "IANA name", "home": "include watcher alerts",
                      "mailbox": "from briefing or empty", "proactive": "use local AI", "preferences": "owner's notification rules, up to 500 characters"}),
    "nighttime_test": ("POST", "/api/system/nighttime/test", "Power off for a few minutes to prove the box can wake itself." + _AWAY, {}),
    "nighttime_test_confirm": ("POST", "/api/system/nighttime/confirm-test", "Accept a wake test that worked.", {"id": "test_candidate id from nighttime_get"}),
    "self_test": ("POST", "/api/system/selftest", "Check that the box's services really work.", {}),
    "system": ("GET", "/api/system/config", "System switches and their state.", {}),
    "system_set": ("POST", "/api/system/config", "Turn a system switch on or off. openclaw is you.",
                   {"feature": '"remote_ssh", "watchdog", "cron", "pci" or "openclaw"', "action": '"enable" or "disable"'}),
    "maintenance_mode": ("POST", "/api/maintenance/mode", "Take Nextcloud offline for maintenance, or bring it back.", {"mode": '"on" or "off"'}),
    "redis_repair": ("POST", "/api/redis/configure", "Configure Nextcloud's cache again.", {}),
    "ai_models": ("GET", "/api/ai/models", "AI models this box can run, and the current one.", {}),
    "ai_model_switch": ("POST", "/api/ai/model/switch", "Run you on another model, downloading it if needed." + _AWAY, {"model_id": "from ai_models"}),
    "ai_model_delete": ("DELETE", "/api/ai/models/{filename}", "Delete a downloaded model.", {"filename": "from ai_models"}),
    "media_delivery": ("GET", "/api/media/delivery", "Which Telegram chat gets generated pictures and videos.", {}),
    "media_delivery_set": ("POST", "/api/media/delivery", "Change that.", {"target": "chat id from media_delivery"}),
    "media_delivery_retry": ("POST", "/api/media/jobs/{job_id}/retry-delivery", "Send a finished picture or video again.", {"job_id": ""}),
    "zigbee_sticks": ("GET", "/api/hardware/serial", "USB sticks that are plugged in.", {}),
    "zigbee_stick": ("GET", "/api/manager/zigbee", "The stick Home Assistant uses.", {}),
    "zigbee_stick_set": ("POST", "/api/manager/zigbee", "Change it. Restarts Home Assistant.", {"device": 'from zigbee_sticks, or "none"'}),

    # Passwords
    "ha_password_reset": ("POST", "/api/ha/password/adopt", "Set Home Assistant's login to the master password. Restarts it.", {}),
    "master_password": ("POST", "/api/system/master-password", "Change the master password everywhere.", {"current_password": "", "new_password": ""}),
    "recovery": ("GET", "/api/recovery/status", "Whether there is a recovery phrase, and whether it opens backups.", {}),
    "recovery_new_phrase": ("POST", "/api/recovery/regenerate", "Make a new recovery phrase. It is returned this once, and the old one stops working.", {}),
    "recovery_open_backups": ("POST", "/api/recovery/enable-backup-unlock", "Let the current phrase open backups.", {"phrase": ""}),
}


def catalog():
    return {name: {"does": does, "values": values} if values else {"does": does}
            for name, (_, _, does, values) in SETTINGS.items()}


def run(app, name, values):
    """Call the dashboard route behind `name`. Returns (json body, status)."""
    if name not in SETTINGS:
        return {"error": f"There is no '{name}'. Call homebrain.settings without a name for the list."}, 404
    method, path, _, known = SETTINGS[name]
    # A model often writes a boolean as text, and "false" is true to the routes.
    values = {k: {"true": True, "false": False}.get(v, v) if isinstance(v, str) else v
              for k, v in (values or {}).items()}
    if set(values) - set(known):
        return {"error": f"{name} takes these values: {', '.join(known) or 'none'}."}, 400
    for key in re.findall(r"{(\w+)}", path):
        if values.get(key) in (None, ""):
            return {"error": f"{name} needs {key}: {known[key]}"}, 400
        path = path.replace("{%s}" % key, quote(str(values.pop(key)), safe=""))
    client = app.test_client()
    with client.session_transaction() as signed_in:
        signed_in["authenticated"] = True
    sent = {"query_string": values} if method == "GET" else {"json": values}
    response = client.open(path, method=method, **sent)
    body = response.get_json(silent=True)
    if not isinstance(body, dict):
        body = {"result": response.get_data(as_text=True)[:500] if body is None else body}
    body.pop("qr", None)  # an image, thousands of characters long
    return body, response.status_code
