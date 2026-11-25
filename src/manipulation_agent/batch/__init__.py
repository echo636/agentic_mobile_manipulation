"""Batch admission, startup supervision, lifecycle and storage helpers."""


def arm_executor_args(manifest):
    """Pass the same actuator interface to the simulator and the native controller."""
    args = []
    if manifest.get('arm_executor', 'ideal') != 'ideal':
        args.extend(['--arm-executor', manifest['arm_executor']])
    if manifest.get('astra_control_scope'):
        args.extend(['--astra-control-scope', manifest['astra_control_scope']])
    if manifest.get('astra_native_ik'):
        args.append('--astra-native-ik')
    if manifest.get('astra_joints_only'):
        args.append('--astra-joints-only')
    if manifest.get('astra_wrist_cameras'):
        args.append('--astra-wrist-cameras')
    if manifest.get('astra_roboharness'):
        args.append('--astra-roboharness')
    return args
