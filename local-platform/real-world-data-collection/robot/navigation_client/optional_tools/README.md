# Optional tools

This directory is not used by `start_robot_stack.sh`, the 8092 dashboard, or
the formal model client. It keeps maintenance and one-off validation utilities
available without mixing them into the runtime entry points.

- `motion_test.py`, `run_motion_test.sh`: direct trajectory execution test.
- `simple_keyboard_teleop.py`, `run_simple_keyboard.sh`: fallback terminal teleop.
- `run_teleop_record.sh`, `analyze_motion_bag.py`: data collection and bag analysis.
- `collect_local_target_filter.sh`, `capture_dashboard_context.py`: read-only
  collection for offline sampled-local-target projection, head-depth obstacle
  filtering and raw-path migration. The collector records JPEG RGB when the
  compressed camera topics are available (otherwise raw RGB), raw depth,
  CameraInfo, TF, map pose, head/lift state and the full dashboard plan; it never
  publishes a motion or navigation command.
- `offline_local_target_filter.py`: direct-MCAP offline validation. It selects
  the next sampled target, checks head-depth occlusion, and if blocked searches
  the raw Nav2 path from the target back toward (but never behind) the robot's
  nearest raw-path index. It writes JSONL diagnostics and a head/chassis video.
- `costmap_probe.py`: read-only live costmap diagnosis.
- `test_reference_path.py`: reference-path unit tests.
- `benchmark_tasks.example.yaml`, `TIMING_AND_BENCHMARK.md`: benchmark design material.

Run these commands from this directory, or prefix them with `optional_tools/`
when running from the client root.

Camera/lift alignment is maintained separately in `../camera_alignment/`.

For local-target filtering data, plan a target in 8092 first, then run inside
the navigation container:

```bash
cd /opt/xr/turing/user_deploy/internnav_client_realworld/optional_tools
./collect_local_target_filter.sh --label clear_floor
# Press Ctrl+C once to finalize the MCAP bag.
```

Use `--duration-s 30` for a fixed-duration capture or `--check-only` to verify
camera/localization topics without recording. Each output directory contains an
MCAP bag, periodic 8092 state, every distinct raw planning result, calibration
snapshots and the active navigate-client JSONL (including response
`visited_flags` when a model task is running).
