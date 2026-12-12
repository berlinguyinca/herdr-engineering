// Load-robust timing for tests. A wall-clock budget fails on a busy CI host even when the code is fine; process CPU time
// does not grow with other processes, and a scaling ratio (small vs large input) catches a quadratic blowup on any host.
export function cpuMs(fn) {
  const before = process.cpuUsage();
  const value = fn();
  const used = process.cpuUsage(before);
  return { ms: (used.user + used.system) / 1000, value };
}

export function bestCpuMs(fn, runs = 3) {
  let best = Infinity;
  for (let i = 0; i < runs; i += 1) best = Math.min(best, cpuMs(fn).ms);
  return best;
}

// Time `run(small)` and `run(small * factor)`; linear work grows by `factor`, quadratic by `factor ** 2`. Fails above
// `factor * slack`. The small time is floored so a sub-millisecond baseline cannot inflate the ratio.
export function scalingRatio(run, small, factor = 4, floorMs = 5) {
  run(small); // warm-up
  const t1 = Math.max(bestCpuMs(() => run(small)), floorMs);
  const t2 = bestCpuMs(() => run(small * factor));
  return { t1, t2, ratio: t2 / t1 };
}
