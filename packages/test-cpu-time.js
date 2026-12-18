// Load-robust timing for tests. A wall-clock budget fails on a busy CI host even when the code is fine; process CPU time
// does not grow with other processes, so the same budget can be kept without flaking.
export function cpuMs(fn) {
  const before = process.cpuUsage();
  const value = fn();
  const used = process.cpuUsage(before);
  return { ms: (used.user + used.system) / 1000, value };
}
