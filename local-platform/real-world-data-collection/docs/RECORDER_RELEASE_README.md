# VLN Real-World Recorder

ROS 2 recording, MinIO → CPFS verified return, timeline replay and human instruction annotations.

**Release: v0.1.1.** See [SOP.md](SOP.md) for the full Chinese deployment and collection procedure. Each new robot needs a unique profile, verified topic mappings and a short end-to-end acceptance run. This is not a zero-configuration installer for every robot model.

## Components

| Role | Entry point |
| --- | --- |
| Host / container launcher | record / start_record_auto.py |
| Recorder UI and disk guard | recorder_integrated/ |
| Raw-first return / signed cleanup | robot_return_worker.py / robot_verified_cleanup.py |
| CPFS verification and index scheduling | cpfs_pipeline_worker.py |
| MCAP timeline and prompt annotations | timeline_server.py / timeline_annotations.py / replay_static/ |

Raw payloads remain on the robot until a matching Ed25519-signed CPFS verification is received. MinIO upload completion alone does not authorize deletion. Raw recordings and annotations are separate stores.

## Robot startup (after provisioning)

Install code/profile in the existing ROS container at the configured path, install `requirements-robot.txt` in the worker venv, and provision MinIO credentials plus the **existing platform's public receipt key**. System ROS Python must also import `rclpy` and `yaml`. Do not replace running ROS packages.

On the host, after editing `robot_profile.json` as described in the SOP:

```bash
VLN_PROFILE=/home/robot/flash/auto_pipeline/robot_profile.json \
  bash /home/robot/flash/auto_pipeline/record
```

The launcher starts the UI and return worker; it does not begin capture or command robot motion. Open robot-local `http://127.0.0.1:8081/`, select categories, verify, start, enter a task result and finish.

`rec.conf` is the example catalog with optional wrist/manipulation groups. `navigation.conf` is a strict navigation-only list. Both need mapping to the target robot; keep `all_topics: false`.

## CPFS / replay startup (after provisioning)

Reuse an existing central service when joining the current platform. A fresh deployment must install `requirements-dev.txt` in its venv and provision the **private** receipt key only on the CPFS host. The worker reads MinIO credentials from its environment.

```bash
python cpfs_pipeline_worker.py --dest /opt/vln-data/your-platform/data \
  --state-dir /opt/vln-data/your-platform/state \
  --receipt-private-key /opt/vln-data/your-platform/keys/cpfs_receipt_ed25519.pem \
  --timeline-root /opt/vln-data/your-platform/timeline

python timeline_server.py --root /opt/vln-data/your-platform/data \
  --cache /opt/vln-data/your-platform/timeline/cache --port 8091 \
  --annotations-root /opt/vln-data/your-platform/annotations
```

The worker prefers an existing dedicated indexer runtime and otherwise uses its interpreter and the adjacent `timeline_index.py`. Explicit `--timeline-python` and `--timeline-script` overrides are available.

Use SSH forwarding for browser access; do not expose these localhost tools directly to untrusted networks. See the SOP for exact paths, key lifecycle and acceptance steps. `deploy_protected_recorder.py` retains historical deployment defaults; do not use its default targets as a fresh-machine installer.

## Offline checks

```bash
python -m pip install -r requirements-dev.txt -r requirements-test.txt
python tests/run_tests.py
```

The unittest suite uses synthetic fixtures and does not require live ROS. Browser fixture tests are separate. Linux-specific checks may be skipped on Windows; repeat them on Linux before production. Passing offline tests is not evidence of a new robot's end-to-end acceptance.

Credentials, private/public deployment keys, recordings, logs and machine-local profiles are excluded from Git. Never commit them.
