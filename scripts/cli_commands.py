def parse(line):
    command, _, arg = line.strip().partition(" ")
    return command.lower(), arg.strip()
