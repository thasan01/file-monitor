# File Monitor Service — Complete Setup Guide (Ubuntu / systemd)

This guide walks through setting up `file-monitor` from scratch on Ubuntu as a `systemd` service, including service account creation, filesystem/FTP permissions, configuration, mount dependencies, end-to-end verification, and ongoing maintenance.

The concrete examples below use the camera retention setup (`/mnt/storage/das1/iot/camera` uploaded by `ipcamuser` via `vsftpd`, capped at `100 GiB` max / `95 GiB` target per camera folder). Adjust paths, users, and limits as needed for your own watches.

---

## Layout Overview

Keeping the runtime code separate from configuration lets you edit configs or add plugins without reinstalling the package:

| Path | Owner | Purpose |
| :--- | :--- | :--- |
| `/opt/file-monitor/.venv/` | `root:root` | Installed `file-monitor` Python package and CLI binary |
| `/etc/file-monitor/config.json` | `root:root` | Main service configuration |
| `/etc/file-monitor/conf.d/` | `root:root` | Optional drop-in `*.json` watch files |
| `/etc/file-monitor/plugins/` | `root:root` | Optional custom `.py` plugins |
| `/etc/file-monitor/scripts/` | `root:root` | Optional scripts for the `python_script` plugin |
| `/etc/file-monitor/secrets.env` | `root:filemonitor` (`640`) or `filemonitor` (`600`) | Optional `${ENV_VAR}` secrets loaded by `systemd` |
| `/etc/systemd/system/file-monitor.service` | `root:root` | `systemd` unit file |

---

## Prerequisites

1. Ubuntu / Debian Linux with `systemd` and `sudo` access.
2. Python 3.11+ with `venv` support and POSIX ACL tools (`setfacl` / `getfacl`):

```bash
sudo apt update
sudo apt install -y python3-venv acl
```

3. Verify your target storage mount(s) and directory exist:

```bash
findmnt /mnt/storage /mnt/storage/das1
ls -la /mnt/storage/das1/iot/camera
```

---

## Step 1: Create the `filemonitor` Service Account

Create a dedicated, non-login system account and add it to the group that owns your watched directory (here `ipcamuser`):

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin filemonitor
sudo usermod -aG ipcamuser filemonitor
```

Confirm group membership:

```bash
id filemonitor
# Example: uid=997(filemonitor) gid=973(filemonitor) groups=973(filemonitor),1001(ipcamuser)
```

---

## Step 2: Configure Filesystem & Uploader Permissions

For plugins like `rolling_retention` to scan directories, delete old files, and prune empty folders, the `filemonitor` user needs **two things**:

1. **Traverse (`--x`) permission** on every parent directory down to the watched root.
2. **Read + Write + Execute (`rwx`) permission** on the watched directory and all subdirectories (in Linux, deleting a file or removing an empty subdirectory requires write permission on its **parent directory**).

### 2a. Grant traversal on restricted parent directories

If a parent mount/folder (such as `/mnt/storage/das1`) is private (`700` or `710` owned by another user), grant `filemonitor` traverse-only (`--x`) access via ACL:

```bash
sudo setfacl -m u:filemonitor:--x /mnt/storage/das1
```

Verify the ACL:

```bash
getfacl /mnt/storage/das1
# Should include: user:filemonitor:--x
```

### 2b. Make existing watched directories group-writable

Because `filemonitor` is in the `ipcamuser` group, ensure all existing directories under the watch root have group `rwx`:

```bash
sudo find /mnt/storage/das1/iot/camera -type d -exec chmod g+rwx {} +
```

*(Using `-type d` avoids changing execute bits on regular files or helper scripts.)*

### 2c. Make *future* uploads group-writable (e.g. `vsftpd`)

If an FTP/SFTP daemon or camera uploader creates new date/hour subdirectories with umask `027` (`drwxr-x---`), `filemonitor` will get `Permission denied` when trying to prune those future folders.

> **Important Linux gotcha:** Relying solely on default ACLs does **not** override `vsftpd`'s `local_umask=027`—the `027` mode drops the ACL mask to `r-x`, stripping effective write permission. Setting `local_umask=007` ensures newly created folders are `drwxrwx---` (`0770`) and files are `-rw-rw----` (`0660`), keeping them private from `other` while writable by group `ipcamuser` (including `filemonitor`).

Update the `vsftpd` user config (for `ipcamuser`, `/etc/vsftpd_user_conf/ipcamuser`):

```bash
sudo sed -i 's/^local_umask=027$/local_umask=007/' /etc/vsftpd_user_conf/ipcamuser
sudo systemctl restart vsftpd
```

Verify `/etc/vsftpd_user_conf/ipcamuser`:

```ini
write_enable=YES
allow_writeable_chroot=YES
local_root=/mnt/storage/das1/iot/camera
local_umask=007
```

### 2d. Verify `filemonitor` can reach and read the watched tree

```bash
sudo -u filemonitor ls -la /mnt/storage/das1/iot/camera
```

If this returns `Permission denied`, check permissions/ACLs on every parent component with:

```bash
namei -l /mnt/storage/das1/iot/camera
```

---

## Step 3: Install `file-monitor` into `/opt/file-monitor`

Create a dedicated virtual environment and install the package from your local repository:

```bash
sudo mkdir -p /opt/file-monitor
sudo python3 -m venv /opt/file-monitor/.venv
sudo /opt/file-monitor/.venv/bin/pip install /home/raiyan/dev/file-monitor
```

*(Alternative: build a wheel on a dev machine with `.venv/bin/pip wheel --no-deps . -w dist/` and install it with `sudo /opt/file-monitor/.venv/bin/pip install dist/file_monitor-*.whl`.)*

Verify the installed CLI:

```bash
/opt/file-monitor/.venv/bin/file-monitor --help
```

---

## Step 4: Create `/etc/file-monitor` and `config.json`

Create the configuration and extension directories:

```bash
sudo mkdir -p /etc/file-monitor/{conf.d,plugins,scripts}
```

Write `/etc/file-monitor/config.json`:

```bash
sudo tee /etc/file-monitor/config.json > /dev/null <<'EOF'
{
  "plugin_dirs": [],
  "include_dirs": [],
  "workers": 2,
  "watches": [
    {
      "name": "camera-retention",
      "path": "/mnt/storage/das1/iot/camera",
      "recursive": true,
      "events": ["created", "moved"],
      "plugin": "rolling_retention",
      "config": {
        "min_age_seconds": 300,
        "rules": [
          {
            "folder": "*",
            "max_size": "100 GiB",
            "target_size": "95 GiB"
          }
        ]
      }
    }
  ]
}
EOF
```

### Understanding `rolling_retention` modes

- **Per-child-folder mode (shown above):** Uses `"rules": [{"folder": "*", "max_size": "100 GiB", "target_size": "95 GiB"}]`. Each immediate subfolder (e.g. each camera) gets its own independent `100 GiB` limit and prunes down to `95 GiB` when exceeded. You can also list specific patterns before `*` (first matching rule wins), e.g. `"folder": "FrontDoorbell"`.
- **Flat total cap mode:** Omit `"rules"` and place `"max_size"` and `"target_size"` directly under `"config"` to cap the entire watched directory as one combined pool.
- **`min_age_seconds`:** Files modified within this grace window (default `300` seconds) are never deleted, protecting active uploads.

### Optional: Secrets file (only if using `${ENV_VAR}` placeholders)

If any watch uses `${SOME_SECRET}` (for example, a `webhook` Authorization header):

```bash
sudo touch /etc/file-monitor/secrets.env
sudo chown root:filemonitor /etc/file-monitor/secrets.env
sudo chmod 640 /etc/file-monitor/secrets.env
# Add KEY=VALUE lines inside /etc/file-monitor/secrets.env
```

---

## Step 5: Validate Configuration (as `filemonitor`)

Always validate **as the `filemonitor` user**—this verifies both JSON/plugin syntax *and* that `filemonitor` can actually access every watched path:

```bash
sudo -u filemonitor /opt/file-monitor/.venv/bin/file-monitor \
  --config /etc/file-monitor/config.json \
  --validate-only
```

Expected output:

```text
INFO Configuration valid: 1 watch(es), 2 worker(s)
INFO   - camera-retention: /mnt/storage/das1/iot/camera -> rolling_retention (created,moved)
```

### Optional: Safe dry-run preview

Before enabling live deletions, you can run interactively in dry-run mode (logs what *would* be deleted without removing anything; press `Ctrl+C` to stop):

```bash
sudo -u filemonitor /opt/file-monitor/.venv/bin/file-monitor \
  --config /etc/file-monitor/config.json \
  --dry-run --verbose
```

---

## Step 6: Install & Start the `systemd` Service

Copy the unit file from the repository and make sure `RequiresMountsFor=` lists **every mount point** that your watches depend on (e.g. both `/mnt/storage` and `/mnt/storage/das1`):

```bash
sudo cp /home/raiyan/dev/file-monitor/file-monitor.service /etc/systemd/system/file-monitor.service
sudo sed -i 's|^RequiresMountsFor=/mnt/storage$|RequiresMountsFor=/mnt/storage /mnt/storage/das1|' \
  /etc/systemd/system/file-monitor.service
```

Confirm `/etc/systemd/system/file-monitor.service` looks like this:

```ini
[Unit]
Description=Generic plugin-driven file monitor service
After=local-fs.target network-online.target
Wants=network-online.target
RequiresMountsFor=/mnt/storage /mnt/storage/das1

[Service]
Type=simple
User=filemonitor
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=-/etc/file-monitor/secrets.env
ExecStart=/opt/file-monitor/.venv/bin/file-monitor --config /etc/file-monitor/config.json
ExecReload=/bin/kill -HUP $MAINPID
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Reload `systemd`, enable on boot, and start the service:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now file-monitor
```

Check status and startup logs:

```bash
systemctl status file-monitor --no-pager -l
journalctl -u file-monitor -n 30 --no-pager
```

Look for:

```text
INFO Watching /mnt/storage/das1/iot/camera [camera-retention] -> plugin 'rolling_retention' on created,moved
```

---

## Step 7: End-to-End Verification

### 1. Watch live logs

```bash
journalctl -u file-monitor -f
```

### 2. Trigger a test event (optional)

`rolling_retention` runs on file creation/move inside a watched child folder. If no camera is currently uploading, you can safely trigger a scan on a specific camera folder by creating and removing an empty marker file:

```bash
touch /mnt/storage/das1/iot/camera/<CAMERA_FOLDER>/.retention_trigger \
  && rm -f /mnt/storage/das1/iot/camera/<CAMERA_FOLDER>/.retention_trigger
```

- If the folder exceeds `max_size`, the logs will show it pruning down to `target_size` with no `Permission denied` warnings.
- Verify disk usage afterward:

```bash
du -sh /mnt/storage/das1/iot/camera/*
du -sh /mnt/storage/das1/iot/camera
```

---

## Day-2 Operations

### Changing configuration without restarting (hot reload)

1. Edit `/etc/file-monitor/config.json` (or drop-in files in `/etc/file-monitor/conf.d/` if enabled via `"include_dirs": ["/etc/file-monitor/conf.d"]`).
2. Validate as `filemonitor`:
   ```bash
   sudo -u filemonitor /opt/file-monitor/.venv/bin/file-monitor \
     --config /etc/file-monitor/config.json --validate-only
   ```
3. Reload gracefully via `SIGHUP` (if validation fails, the existing watches remain active):
   ```bash
   sudo systemctl reload file-monitor
   ```

### Upgrading the `file-monitor` package

```bash
sudo /opt/file-monitor/.venv/bin/pip install --upgrade /home/raiyan/dev/file-monitor
sudo systemctl restart file-monitor
```

### Moving a watched directory to a new drive/path

Whenever you move storage (for example, from an SSD to a new DAS mount), update all five places:

1. Parent directory traversal ACL (`sudo setfacl -m u:filemonitor:--x <new_mount>`)
2. Subdirectory group write permissions + uploader umask (`local_umask=007`)
3. Uploader user's home directory in `/etc/passwd` (`sudo usermod -d <new_path> ipcamuser`) — **`vsftpd` fails logins silently after `OK LOGIN` if the `/etc/passwd` home directory is deleted, even when `local_root` is set**
4. Watch `path` in `/etc/file-monitor/config.json`
5. `RequiresMountsFor=` in `/etc/systemd/system/file-monitor.service`, followed by `systemctl daemon-reload && systemctl restart file-monitor`

---

## Troubleshooting

| Symptom | Likely Cause | How to Check / Fix |
| :--- | :--- | :--- |
| Service is `active (running)`, near-zero CPU, no log activity after startup | Watching the wrong path (e.g. old directory) | Compare `path` in `/etc/file-monitor/config.json` against where files are actually being written (`ls -lt` or `/etc/vsftpd_user_conf/*`). |
| `Watch ... path must be an existing directory` during `--validate-only` | `filemonitor` lacks `--x` on a parent directory or drive isn't mounted | Run `namei -l <path>` and `getfacl <parent>`; grant `sudo setfacl -m u:filemonitor:--x <parent>`. |
| `WARNING Cannot delete ...: [Errno 13] Permission denied` | Subdirectories are `drwxr-x---` (missing group write) | Run `sudo find <watch_root> -type d -exec chmod g+rwx {} +` and set `local_umask=007` in uploader config. |
| `OSError: [Errno 28] No space left on device` (inotify limit) | Too many recursive subdirectories for `fs.inotify.max_user_watches` | Check `find <watch_root> -type d \| wc -l` vs `sysctl fs.inotify.max_user_watches`. Raise it in `/etc/sysctl.d/99-inotify.conf` (`fs.inotify.max_user_watches=524288`) and run `sudo sysctl --system`. |
| `Invalid service configuration: Environment variable '...' is not set` | Missing variable referenced via `${VAR}` in `config.json` | Define the variable in `/etc/file-monitor/secrets.env` (readable by `filemonitor`) or remove the unused watch referencing it. |
| Cameras log `OK LOGIN` in `/var/log/vsftpd.log` with no `230 Login successful.` and no uploads | Uploader's `/etc/passwd` home directory no longer exists (e.g. old directory deleted) | Check `getent passwd ipcamuser` and point it to the active path with `sudo usermod -d /mnt/storage/das1/iot/camera ipcamuser`. |
