# File Monitor Service

A lightweight, plugin-driven filesystem monitoring service built on `watchdog` and Python's standard library. Watches multiple directories, filters filesystem events, and dispatches them to decoupled, reusable plugins.

See [docs/design.md](docs/design.md) for the full architecture and a step-by-step guide to creating plugins.

## Built-in Plugins

- **`rolling_retention`**: Enforces oldest-first size caps on any watched directory (either per immediate child folder via glob rules, or across the watch root itself).
- **`webhook`**: Sends normalized event payloads as JSON over HTTP/HTTPS with configurable headers, retries, and `${ENV_VAR}` secret expansion.
- **`python_script`**: Runs an external Python script in an isolated subprocess, passing event JSON on `stdin` and `FILE_MONITOR_*` environment variables.

## Local Development Quickstart

1. Create a virtual environment and install the package in editable mode:

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
```

2. Copy `config.example.json` to `config.json` and edit watched paths and plugins.
3. Validate your config before running:

```sh
.venv/bin/file-monitor --config config.json --validate-only
```

4. Preview actions without side effects:

```sh
.venv/bin/file-monitor --config config.json --dry-run --verbose
```

5. Run the service:

```sh
.venv/bin/file-monitor --config config.json
```

## Deploying as a systemd Service (Ubuntu)

0. Create the filemonitor service account. Optional: add the account to any additional secondary groups (ex: `ipcamuser`).  
```sh
sudo useradd --system --no-create-home --shell /usr/sbin/nologin filemonitor
# Add filemonitor to whatever group owns /mnt/storage/iot/camera, e.g.:
sudo usermod -aG ipcamuser filemonitor
```

The service installs as a Python package into `/opt/file-monitor/.venv` (runtime code only—tests and docs are excluded), while configuration and custom plugins live in `/etc/file-monitor`.

1. **Create the service venv and install the package**:

```sh
sudo python3 -m venv /opt/file-monitor/.venv
sudo /opt/file-monitor/.venv/bin/pip install /path/to/file-monitor
```

*(Alternatively, build a portable wheel on your dev machine with `.venv/bin/pip wheel --no-deps . -w dist/` and install it with `sudo /opt/file-monitor/.venv/bin/pip install dist/file_monitor-*.whl`.)*

2. **Create configuration and extension directories in `/etc/file-monitor`**:

```sh
sudo mkdir -p /etc/file-monitor/{conf.d,plugins,scripts}
sudo cp config.example.json /etc/file-monitor/config.json
# Edit /etc/file-monitor/config.json for your paths and plugins
```

*(Optional)* If your config uses `${ENV_VAR}` secrets for webhooks or scripts:

```sh
sudo touch /etc/file-monitor/secrets.env
sudo chmod 600 /etc/file-monitor/secrets.env
```

3. **Install and start [file-monitor.service](file-monitor.service)** (set `User=` in the unit file to a user with access to your watched paths):

```sh
sudo cp file-monitor.service /etc/systemd/system/file-monitor.service
sudo systemctl daemon-reload
sudo systemctl enable --now file-monitor
```

4. **Validate and reload on config or plugin changes** (no package redeploy required):

```sh
# Validate before reloading
/opt/file-monitor/.venv/bin/file-monitor \
  --config /etc/file-monitor/config.json --validate-only

# Gracefully reload config and plugins via SIGHUP (old config stays active if validation fails)
sudo systemctl reload file-monitor
```

5. **Upgrading the core package later**:

```sh
sudo /opt/file-monitor/.venv/bin/pip install --upgrade /path/to/file-monitor
sudo systemctl restart file-monitor
```

## Tests

```sh
.venv/bin/python -m unittest discover -s tests -v
```
# file-monitor
# file-monitor
