# InternNav robot client v2

Robot-side ROS2 client for the `/api/init_session` and `/api/navigate` API.

The configured deployment map is `xuehua_9F`. Start localization separately (the
vendor GUI command is shown below), then `start_robot_stack.sh` starts the
InternNav backend on 8092 and the reused map viewer on 8091.
The client uses fresh `/tracked_pose` data in `map`; it falls back to `/odom` only
when localization is unavailable, in which case map A* remains disabled.
An Ego target in odom fallback mode is sent as a single endpoint
`[[goal_x, goal_y, goal_z]]`; it is not interpolated or resampled.

The robot has three front RGB-D cameras. Their current optical-center heights
relative to `base_link` are head 1.484 m, chest 1.166 m, and chassis 0.166 m.
The model API currently consumes head RGB-D and chassis RGB-D; the chest camera
is available to the robot navigation/perception stack but is not a model input.

Run `./run_client.sh --mode observe` first. See `config.yaml` for topics and the
model service URL. `--mode navigate` runs the complete sensor, inference and
trajectory execution flow.

The viewer shows the occupancy map, live map-frame robot pose, chassis RGB with
pixel goal, reference path, visited trajectory and model future trajectory.
By default `/api/plan` calls the standalone `static_grid_planner.py`: it uses the
saved PGM, configurable inflation and nearest-free-cell snapping, and
never calls a ROS navigation action. Set `planning.backend: nav2` to restore
`ComputePathToPose`. Neither backend executes the generated path; the explicitly
labelled execution button starts the model client, which remains responsible for
trajectory execution.

The same planner can be called without the dashboard:

```bash
./run_static_plan.sh \
  --map-yaml /opt/xr/turing/map_data/xuehua_9F/2d_map/map_2d.yaml \
  --start 3.59 23.81 --goal 4.60 23.81 --fixed-count 5
```

Start only the backend when debugging it directly:

```bash
./run_dashboard.sh --host 0.0.0.0 --port 8092
```

Open `http://<robot-ip>:8091` after running `start_robot_stack.sh`.
In viewer's “新连接” form enter IP `PRIVATE_NETWORK_HOST` and port `8092`.
Port 8091 is only the web page; 8092 is the viewer-compatible InternNav backend.
Stopping the task or pressing Ctrl+C cancels the active navigation task.
`127.0.0.1` is only usable inside the robot/container; from another machine use
`http://PRIVATE_NETWORK_HOST:8091`.

The client stops successfully when the final XY distance is at most 0.5 m, when
the model returns discrete STOP (0), or manually. It stops with a timeout status
after 100 successful model steps.

Camera alignment is an independent module under `camera_alignment/` and is not
started by the formal stack. It is check-only by default:

```bash
./camera_alignment/run_camera_alignment.sh
```

After checking head clearance and direction with an operator, `--apply` moves
only the head pan/tilt through `/hal/head/pan_tilt_control`. It never commands the
chassis. See `camera_alignment/camera_alignment.yaml` and the deployment document
before using it.

Example reference path:

```bash
./run_client.sh --mode navigate \
  --reference-path-json '[[1.0, 0.0, 0.0], [2.0, 0.5, 0.0]]'
```

Start the complete UI/backend stack with:

```bash
# Recommended after a robot/container restart. It starts localization only when
# /tracked_pose is absent, then starts 8092 and 8091 idempotently.
./start_robot_stack.sh --start-localization
```

If localization is already healthy, use `./start_robot_stack.sh`; it does not
restart or switch the active map. The individual entries are:

```bash
./run_localization.sh xuehua_9F  # skips itself when map-frame /tracked_pose is live
./start_dashboard_8092.sh        # API/debug UI; web-keyboard ROS bridge starts on demand
./start_viewer_8091.sh           # map/robot Viewer
```

Open `http://<robot-ip>:8092` for direct debug and W/S/A/D keyboard control.
Click “启用网页键盘” once to take persistent keyboard ownership. Key release,
Space, browser blur, or lost HTTP heartbeats sends zero velocity but keeps the
takeover active; click the same button again to release it. During takeover the
model keeps inferring and updating its preview, while trajectory publication is
suppressed. The convenience teleop publishes
`/chassis/cmd_vel`; keep the physical emergency stop within reach.

On robot 7, port 8092 is supervised by the host service
`internnav-dashboard-8092.service`. It waits for
`ex001_turind_3d-navigation-1` and automatically restores the dashboard after a
container restart or client failure. After editing code in the bind-mounted
directory, reload only the client with:

```bash
sudo systemctl restart internnav-dashboard-8092
systemctl status internnav-dashboard-8092
curl --noproxy '*' -fsS http://127.0.0.1:8092/healthz
journalctl -u internnav-dashboard-8092 -f
```

`start_dashboard_8092.sh` uses `nohup`, which survives an SSH disconnect but
does not survive a navigation-container restart. The systemd unit is therefore
the default long-running deployment method on robot 7.

The task panel also selects a trajectory tracker. `vendor` (default) publishes
Ego poses to `/trajectory_chunk/odom_from_start_position`. `mpc` sends the same
poses to the standalone `/internnav/mpc_tracker/command` interface; the tracker
runs at 10 Hz and directly publishes `/chassis/cmd_vel`. MPC therefore does not
use the vendor trajectory controller's obstacle handling. Switching/stopping a
task sends an MPC stop command and zero velocity. `run_dashboard_stack.sh`
starts both Dashboard and `mpc_tracker_service.py`; CasADi is installed in the
`internnav-client-v2` environment on robot 7.

If `/tracked_pose` is absent, launch the vendor localization GUI first:

```bash
source /opt/xr/bot/setup.bash
ros2 run alg_interface command_client_gui.py
```

Model trajectories are published directly as Ego poses to
`/trajectory_chunk/odom_from_start_position` with `chunk_id=0`; the controller
records the current robot pose as the origin for each model step.

`./start_robot_stack.sh --start-localization` asks the existing localization
helper to start the map configured in `config.yaml` (`xuehua_9F` on the deployed
robot); the helper does nothing when the correct map-frame `/tracked_pose` is live.

For simple manual repositioning in an open area:

```bash
./optional_tools/run_simple_keyboard.sh
```

Use W/S/A/D, Space to stop and Q to exit. Releasing a movement key stops after
the short key timeout.

Minimal execution tests use `/trajectory_chunk/odom_from_start_position` with
`chunk_id=0`, so the controller records the current robot pose as the Ego origin.
Stop the Dashboard navigation task first; the script refuses to publish while a
navigation model client is running:

```bash
./optional_tools/run_motion_test.sh discrete forward
./optional_tools/run_motion_test.sh discrete left
./optional_tools/run_motion_test.sh discrete right
./optional_tools/run_motion_test.sh discrete stop
./optional_tools/run_motion_test.sh ego '[[0.2,0.0],[0.5,0.1]]'
```

Teleoperate at 0.30 m/s and 0.30 rad/s while recording the three RGB-D cameras,
camera info, odom/localization, TF, joints, lidar/IMU and command topics:

```bash
./optional_tools/run_teleop_record.sh
# Optional output root:
./optional_tools/run_teleop_record.sh /home/robot/internnav_bags
```

Press Q to stop teleoperation and finalize the MCAP rosbag.
