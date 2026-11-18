"""Batch admission, startup supervision, lifecycle and storage helpers."""


def arm_executor_args(manifest):
    """Pass the same actuator interface to the simulator and the native controller."""
    args = []
    if manifest.get('arm_executor', 'ideal') != 'ideal':
        args.extend(['--arm-executor', manifest['arm_executor']])
    if manifest.get('astra_control_scope'):
        args.extend(['--astra-control-scope', manifest['astra_control_scope']])
    return args
