"""Interactive judge for the control contest.

Usage: python3 judge.py <code file> < testcase

The code file consists of two lines: the base64-encoded simulator module provided by the organizer, and the
base64-encoded Python program submitted by the participant. The testcase is a JSON object:

    {"name": "P00", "public": true, "timeLimit": {"response": 1.0, "total": 8.0}, "case": {...}}

The judge runs as root. The submitted program is run as an unprivileged user in a fresh working directory,
so that it cannot read the testcases, the simulator or the judge itself. A single JSON object is written to
stdout as the result of the testcase. The details of the simulation (`result`) and the stderr of the program
are included only for public testcases.

The simulator module must define `Simulation(case: dict)` with the following methods:

    initial_input() -> str            lines sent to the program first
    observe() -> str | None           next line sent to the program, or None when the simulation is over
    step(line: str) -> None           applies a line printed by the program; raises ValueError if invalid
    result() -> dict                  the result of the simulation, containing an integer `score`
"""

import base64
import json
import os
import resource
import selectors
import shutil
import signal
import subprocess
import sys
import time
import types

SANDBOX_UID = 65534
SANDBOX_GID = 65534
SANDBOX_ROOT = '/sandbox'
WORLD_WRITABLE_DIRECTORIES = ('/dev/shm', '/var/tmp', '/run/lock', '/dev/mqueue')
MAX_LINE_LENGTH = 1024
MAX_STDERR_LENGTH = 4096
DEFAULT_RESPONSE_TIME_LIMIT = 1.0
DEFAULT_TOTAL_TIME_LIMIT = 8.0


class ProtocolError(Exception):
	pass


def lock_down():
	# The testcases, the code file and the results are in /tmp. Make it inaccessible from the submitted program.
	# This runs before the program of the first testcase is started.
	os.chmod('/tmp', 0o700)


def load_simulator(source):
	module = types.ModuleType('simulator')
	exec(compile(source, 'simulator.py', 'exec'), module.__dict__)
	return module


def drop_privileges():
	os.setsid()
	os.setgroups([])
	os.setgid(SANDBOX_GID)
	os.setuid(SANDBOX_UID)
	resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
	resource.setrlimit(resource.RLIMIT_NPROC, (256, 256))
	resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024 * 1024, 64 * 1024 * 1024))


def kill_sandbox_processes():
	# kill(-1) as the sandbox user kills every process of the user, including the daemons left by the program
	pid = os.fork()
	if pid == 0:
		try:
			os.setgid(SANDBOX_GID)
			os.setuid(SANDBOX_UID)
			os.kill(-1, signal.SIGKILL)
		finally:
			os._exit(0)
	os.waitpid(pid, 0)


def remove_sandbox_files():
	# Do not let the program carry information over to the next testcase through world-writable directories
	for directory in WORLD_WRITABLE_DIRECTORIES:
		try:
			entries = list(os.scandir(directory))
		except OSError:
			continue
		for entry in entries:
			try:
				if entry.stat(follow_symlinks=False).st_uid != SANDBOX_UID:
					continue
				if entry.is_dir(follow_symlinks=False):
					shutil.rmtree(entry.path, ignore_errors=True)
				else:
					os.unlink(entry.path)
			except OSError:
				pass


class Program:
	def __init__(self, code_path, workdir, response_time_limit, total_time_limit):
		self.process = subprocess.Popen(
			['python3', '-u', code_path],
			stdin=subprocess.PIPE,
			stdout=subprocess.PIPE,
			stderr=subprocess.PIPE,
			bufsize=0,
			cwd=workdir,
			env={
				'PATH': '/usr/local/bin:/usr/bin:/bin',
				'HOME': workdir,
				'TMPDIR': workdir,
				'LANG': 'C.UTF-8',
				'PYTHONDONTWRITEBYTECODE': '1',
				'OMP_NUM_THREADS': '1',
				'OPENBLAS_NUM_THREADS': '1',
			},
			preexec_fn=drop_privileges,
			close_fds=True,
		)
		self.selector = selectors.DefaultSelector()
		self.selector.register(self.process.stdout, selectors.EVENT_READ, 'stdout')
		self.selector.register(self.process.stderr, selectors.EVENT_READ, 'stderr')
		self.buffer = b''
		self.stderr = b''
		self.stdout_closed = False
		self.response_time_limit = response_time_limit
		self.deadline = time.monotonic() + total_time_limit

	def send(self, text):
		try:
			self.process.stdin.write(text.encode())
			self.process.stdin.flush()
		except (BrokenPipeError, ValueError):
			raise ProtocolError('program exited before consuming input')

	def poll(self, deadline):
		timeout = deadline - time.monotonic()
		if timeout <= 0:
			return False
		for key, _ in self.selector.select(timeout):
			data = os.read(key.fileobj.fileno(), 65536)
			if key.data == 'stderr':
				if not data:
					self.selector.unregister(key.fileobj)
				elif len(self.stderr) < MAX_STDERR_LENGTH:
					self.stderr += data[:MAX_STDERR_LENGTH - len(self.stderr)]
			elif not data:
				self.selector.unregister(key.fileobj)
				self.stdout_closed = True
			else:
				self.buffer += data
		return True

	def read_line(self):
		deadline = min(self.deadline, time.monotonic() + self.response_time_limit)
		while b'\n' not in self.buffer:
			if len(self.buffer) > MAX_LINE_LENGTH:
				raise ProtocolError('output line too long')
			if self.stdout_closed:
				raise ProtocolError('unexpected EOF')
			if not self.poll(deadline):
				raise ProtocolError('time limit exceeded (did you flush stdout?)')
		line, self.buffer = self.buffer.split(b'\n', 1)
		if len(line) > MAX_LINE_LENGTH:
			raise ProtocolError('output line too long')
		try:
			return line.decode('ascii')
		except UnicodeDecodeError:
			raise ProtocolError('output is not ASCII')

	def finish(self):
		try:
			self.process.stdin.close()
		except BrokenPipeError:
			pass
		deadline = min(self.deadline, time.monotonic() + 1.0)
		while not self.stdout_closed:
			if self.buffer.strip():
				raise ProtocolError('unexpected additional output')
			if not self.poll(deadline):
				raise ProtocolError('program did not exit after the end of input')
		if self.buffer.strip():
			raise ProtocolError('unexpected additional output')
		try:
			code = self.process.wait(timeout=max(0.01, deadline - time.monotonic()))
		except subprocess.TimeoutExpired:
			raise ProtocolError('program did not exit after the end of input')
		if code != 0:
			raise ProtocolError(f'program exited with status {code}')

	def drain_stderr(self):
		# Collect the rest of stderr (e.g. a traceback printed just before exiting) without waiting long
		deadline = time.monotonic() + 0.2
		while self.selector.get_map() and self.poll(deadline):
			pass

	def close(self):
		try:
			os.killpg(self.process.pid, signal.SIGKILL)
		except (ProcessLookupError, PermissionError):
			pass
		self.process.wait()
		self.selector.close()
		for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
			try:
				stream.close()
			except (BrokenPipeError, OSError):
				pass


def run(simulator, code, testcase):
	limits = testcase.get('timeLimit') or {}
	response_time_limit = float(limits.get('response', DEFAULT_RESPONSE_TIME_LIMIT))
	total_time_limit = float(limits.get('total', DEFAULT_TOTAL_TIME_LIMIT))

	simulation = simulator.Simulation(testcase.get('case') or {})

	workdir = os.path.join(SANDBOX_ROOT, f'run-{os.getpid()}')
	os.mkdir(workdir, 0o700)
	os.chown(workdir, SANDBOX_UID, SANDBOX_GID)
	code_path = os.path.join(workdir, 'main.py')
	with open(code_path, 'wb') as file:
		file.write(code)
	os.chown(code_path, SANDBOX_UID, SANDBOX_GID)

	error = None
	started_at = time.monotonic()
	program = Program(code_path, workdir, response_time_limit, total_time_limit)
	try:
		program.send(simulation.initial_input())
		while True:
			line = simulation.observe()
			if line is None:
				break
			program.send(line)
			try:
				simulation.step(program.read_line())
			except ValueError as e:
				raise ProtocolError(f'invalid output: {e}')
		# A program whose simulation ended early (e.g. out of bounds) does not have to exit cleanly
		if not simulation.result().get('failed', False):
			program.finish()
	except ProtocolError as e:
		error = str(e)
	finally:
		program.drain_stderr()
		program.close()
		kill_sandbox_processes()
		shutil.rmtree(workdir, ignore_errors=True)
		remove_sandbox_files()
	elapsed = time.monotonic() - started_at

	result = simulation.result()
	score = 0 if error is not None else int(result.get('score', 0))
	failed = error is not None or bool(result.get('failed', False))
	if error is not None:
		result['score'] = 0
		result['failed'] = True
		result['error'] = error

	output = {
		'name': testcase.get('name'),
		'score': score,
		'failed': failed,
		'error': error if error is not None else result.get('error'),
		'elapsed': round(elapsed, 3),
	}
	if testcase.get('public') is True:
		output['result'] = result
		output['stderr'] = program.stderr.decode('utf-8', errors='replace')
	return output


def main():
	lock_down()

	with open(sys.argv[1], 'rb') as file:
		lines = file.read().split(b'\n')
	simulator_source = base64.b64decode(lines[0]).decode('utf-8')
	code = base64.b64decode(lines[1]) if len(lines) > 1 else b''

	testcase = json.loads(sys.stdin.read())
	simulator = load_simulator(simulator_source)
	output = run(simulator, code, testcase)
	sys.stdout.write(json.dumps(output, ensure_ascii=False, separators=(',', ':'), allow_nan=False))
	sys.stdout.write('\n')


if __name__ == '__main__':
	main()
