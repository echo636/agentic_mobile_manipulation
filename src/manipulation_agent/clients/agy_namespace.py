"""Mount an agy MCP configuration with inherited provider variables only inside its namespace."""
import json
import os
from pathlib import Path
import sys
import tempfile


def main(config_path, names, command):
    config = json.loads(Path(config_path).read_text())
    server = config['mcpServers']['manipulation']
    env = server.setdefault('env', {})
    env.update({name: os.environ[name] for name in json.loads(names) if name in os.environ})
    with tempfile.TemporaryFile(mode='w+', dir='/dev/shm') as stream:
        json.dump(config, stream)
        stream.seek(0)
        fd = stream.fileno()
        os.set_inheritable(fd, True)
        command[command.index('--ro-bind-data') + 1] = str(fd)
        os.execv(command[0], command)


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2], sys.argv[3:])
