# Camera alignment

This directory is a standalone ROS 2 camera/lift alignment utility. It is not
imported or started by the InternNav client, Dashboard, or robot stack.

## Files

- `camera_alignment.yaml`: simulation targets, robot topics, joint limits and speeds.
- `camera_alignment.py`: reads CameraInfo, TF and joint states; optionally sends commands.
- `run_camera_alignment.sh`: sources the robot ROS environment and starts the tool.

## Run independently

Run inside the robot navigation container:

```bash
cd /opt/xr/turing/user_deploy/internnav_client_realworld/camera_alignment

# Read-only report; this is the default and does not move any mechanism.
./run_camera_alignment.sh

# Move only head yaw/pitch to the configured target.
./run_camera_alignment.sh --apply

# Move only the lift to the configured absolute height.
./run_camera_alignment.sh --apply-lift
```

Both physical adjustments can be requested together, but running and checking
them separately is recommended:

```bash
./run_camera_alignment.sh --apply --apply-lift
```

Use a different configuration when needed:

```bash
./run_camera_alignment.sh --config /absolute/path/camera_alignment.yaml
```

Before `--apply` or `--apply-lift`, stop the model client and manual teleop,
clear the head/lift workspace, keep the physical emergency stop available, and
verify the configured limits. The chassis camera is fixed and is never commanded.
