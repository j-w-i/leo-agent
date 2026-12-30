import test from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { EventEmitter } from "node:events";
import { PassThrough } from "node:stream";
import { fileURLToPath } from "node:url";
import React from "react";
import { render, useInput } from "ink";

import {
  ENTER_ALT_SCREEN_AND_MOUSE,
  LEAVE_ALT_SCREEN_AND_MOUSE,
  bottomOffset,
  enterAltScreenWithMouse,
  isMouseInput,
  isPinned,
  scrollBy,
  scrollbar,
  sliceLines,
  viewport,
  wheelDelta,
} from "../dist/scroll.mjs";

test("viewport clamps to the real range", () => {
  assert.deepEqual(viewport(100, 10, 500), {
    total: 100,
    height: 10,
    maxOffset: 90,
    offset: 90,
  });
  assert.equal(viewport(5, 10, 3).maxOffset, 0);
  assert.equal(viewport(0, 0, 0).height, 1);
  assert.equal(viewport(10, 5, -4).offset, 0);
});

test("page scrolling stops at both ends", () => {
  assert.equal(scrollBy(100, 10, 0, -5), 0);
  assert.equal(scrollBy(100, 10, 0, 10), 10);
  assert.equal(scrollBy(100, 10, 85, 10), 90);
  assert.equal(bottomOffset(100, 10), 90);
  assert.equal(isPinned(100, 10, 90), true);
  assert.equal(isPinned(100, 10, 89), false);
});

test("the scrollbar is absent when everything fits", () => {
  assert.equal(scrollbar(8, 10, 0), null);
});

test("sliceLines windows by summed height, not array index", () => {
  const lines = [
    { id: "a", height: 1 },
    { id: "b", height: 3 },
    { id: "c", height: 1 },
    { id: "d", height: 1 },
    { id: "e", height: 1 },
  ];
  assert.deepEqual(
    sliceLines(lines, 0, 2).map((line) => line.id),
    ["a", "b"],
  );
  assert.deepEqual(
    sliceLines(lines, 2, 3).map((line) => line.id),
    ["b", "c"],
  );
  assert.deepEqual(
    sliceLines(lines, 4, 2).map((line) => line.id),
    ["c", "d"],
  );
  assert.deepEqual(sliceLines(lines, 99, 2), []);
});

test("the thumb grows with the view and travels to the bottom", () => {
  const top = scrollbar(100, 10, 0);
  assert.deepEqual(top, { track: 10, thumbStart: 0, thumbSize: 1 });
  const middle = scrollbar(100, 10, 45);
  assert.equal(middle.thumbSize, 1);
  assert.equal(middle.thumbStart, 5);
  const bottom = scrollbar(100, 10, 90);
  assert.equal(bottom.thumbStart, 9);

  const half = scrollbar(20, 10, 0);
  assert.equal(half.thumbSize, 5);
  assert.equal(scrollbar(20, 10, 10).thumbStart, 5);
});

test("wheelDelta parses SGR wheel up/down with raw or Ink-stripped ESC", () => {
  assert.equal(wheelDelta("\u001b[<64;10;20M"), -3);
  assert.equal(wheelDelta("[<64;10;20M"), -3);
  assert.equal(wheelDelta("\u001b[<65;10;20M"), 3);
  assert.equal(wheelDelta("[<65;10;20M"), 3);
});

test("wheelDelta handles modified wheel buttons (Shift/Meta/Ctrl)", () => {
  assert.equal(wheelDelta("\u001b[<68;1;1M"), -3); // Shift + wheel up
  assert.equal(wheelDelta("\u001b[<72;1;1M"), -3); // Meta + wheel up
  assert.equal(wheelDelta("\u001b[<80;1;1M"), -3); // Ctrl + wheel up
  assert.equal(wheelDelta("\u001b[<69;1;1M"), 3);  // Shift + wheel down
  assert.equal(wheelDelta("\u001b[<81;1;1M"), 3);  // Ctrl + wheel down
  assert.equal(wheelDelta("\u001b[<93;1;1M"), 3);  // Shift+Meta+Ctrl + wheel down
});

test("wheelDelta ignores clicks, drags, releases, horizontal wheel, and malformed input", () => {
  // Clicks, releases, drags, and horizontal wheel are mouse input but produce no vertical scroll.
  for (const seq of [
    "\u001b[<0;10;20M",
    "[<0;10;20m",
    "\u001b[<2;10;20M",
    "\u001b[<32;10;20M",
    "\u001b[<35;10;20M",
    "\u001b[<64;10;20m",
    "\u001b[<66;10;20M",
    "\u001b[<67;10;20M",
  ]) {
    assert.equal(isMouseInput(seq), true, seq);
    assert.equal(wheelDelta(seq), null, seq);
  }
  // Malformed sequences and normal text are neither mouse input nor wheel ticks.
  for (const bad of [
    "",
    "hello",
    "\u001b[A",
    "\u001b[<64;10M",
    "\u001b[<64;10;20",
    "\u001b[<abc;10;20M",
    "x\u001b[<64;10;20M",
    "\u001b[<64;10;20Mx",
  ]) {
    assert.equal(isMouseInput(bad), false, bad);
    assert.equal(wheelDelta(bad), null, bad);
  }
});

test("wheelDelta accumulates concatenated SGR events in one chunk", () => {
  assert.equal(wheelDelta("\u001b[<64;10;20M\u001b[<64;10;20M"), -6);
  assert.equal(wheelDelta("[<65;10;20M\u001b[<65;10;20M\u001b[<65;10;20M"), 9);
  assert.equal(wheelDelta("[<64;10;20M\u001b[<0;10;20M"), -3);
  assert.equal(wheelDelta("\u001b[<64;10;20M\u001b[<65;10;20M"), 0);
});

// Required contract gate before any `ink` ^6 bump (mirrors editing.test.mjs's #516 Probe).
test("Ink contract: useInput delivers SGR mouse sequences to wheelDelta without leaking text", async () => {
  const stdin = new PassThrough();
  stdin.isTTY = true;
  stdin.setRawMode = () => stdin;
  stdin.ref = () => stdin;
  stdin.unref = () => stdin;
  const stdout = new PassThrough();
  stdout.columns = 80;
  stdout.rows = 24;

  const deltas = [];
  const consumedNonWheel = [];
  const insertedText = [];

  function Probe() {
    useInput((chunk, key) => {
      const wheel = wheelDelta(chunk);
      if (wheel !== null) {
        deltas.push(wheel);
        return;
      }
      if (isMouseInput(chunk)) {
        consumedNonWheel.push(chunk);
        return;
      }
      if (!key.ctrl && !key.meta && chunk) {
        insertedText.push(chunk);
      }
    });
    return null;
  }

  const instance = render(React.createElement(Probe), { stdin, stdout, debug: true });
  try {
    await new Promise((resolve) => setTimeout(resolve, 25));

    // Wheel up, wheel down, multi-tick wheel burst, click press/release, then normal typing.
    stdin.write("\u001b[<64;10;5M");
    await new Promise((resolve) => setTimeout(resolve, 20));
    const afterUp = deltas.splice(0).reduce((a, b) => a + b, 0);

    stdin.write("\u001b[<65;10;5M");
    await new Promise((resolve) => setTimeout(resolve, 20));
    const afterDown = deltas.splice(0).reduce((a, b) => a + b, 0);

    stdin.write("\u001b[<64;10;5M\u001b[<64;10;5M");
    await new Promise((resolve) => setTimeout(resolve, 20));
    const afterBurst = deltas.splice(0).reduce((a, b) => a + b, 0);

    stdin.write("\u001b[<0;10;5M");
    await new Promise((resolve) => setTimeout(resolve, 20));
    stdin.write("\u001b[<0;10;5m");
    await new Promise((resolve) => setTimeout(resolve, 20));
    stdin.write("hi");
    await new Promise((resolve) => setTimeout(resolve, 25));

    assert.deepEqual(
      [afterUp, afterDown, afterBurst],
      [-3, 3, -6],
      "Ink's useInput no longer delivers intact SGR mouse-wheel chunks to wheelDelta",
    );
    assert.equal(
      consumedNonWheel.length,
      2,
      "Non-wheel SGR click/release events should be swallowed by isMouseInput",
    );
    assert.equal(
      insertedText.join(""),
      "hi",
      `SGR mouse sequence leaked into text input: ${JSON.stringify(insertedText)}`,
    );
  } finally {
    instance.unmount();
  }
});

test("enterAltScreenWithMouse restores terminal once on unmount, exit, SIGTERM, and SIGHUP", () => {
  for (const trigger of ["unmount", "exit", "SIGTERM", "SIGHUP"]) {
    const writes = [];
    const killed = [];
    const proc = new EventEmitter();
    proc.pid = 4242;
    proc.platform = "linux";
    proc.kill = (pid, sig) => killed.push([pid, sig]);

    const cleanup = enterAltScreenWithMouse({ write: (s) => writes.push(s) }, proc);
    assert.deepEqual(writes, [ENTER_ALT_SCREEN_AND_MOUSE], trigger);

    if (trigger === "unmount") {
      cleanup();
      cleanup();
      assert.deepEqual(killed, []);
    } else {
      proc.emit(trigger);
      // Subsequent exit/cleanup must remain idempotent and never write leave twice.
      proc.emit("exit");
      cleanup();
      if (trigger === "SIGTERM" || trigger === "SIGHUP") {
        assert.deepEqual(killed, [[4242, trigger]], trigger);
      } else {
        assert.deepEqual(killed, []);
      }
    }

    assert.deepEqual(
      writes,
      [ENTER_ALT_SCREEN_AND_MOUSE, LEAVE_ALT_SCREEN_AND_MOUSE],
      trigger,
    );
    assert.equal(proc.listenerCount("exit"), 0, trigger);
    assert.equal(proc.listenerCount("SIGTERM"), 0, trigger);
    assert.equal(proc.listenerCount("SIGHUP"), 0, trigger);
  }
});

test("enterAltScreenWithMouse tolerates broken stdout (EPIPE/EIO) on SIGHUP disconnect", () => {
  const proc = new EventEmitter();
  proc.pid = 99;
  proc.platform = "linux";
  const killed = [];
  proc.kill = (pid, sig) => killed.push([pid, sig]);

  let calls = 0;
  const stdout = {
    write() {
      calls += 1;
      if (calls > 1) throw new Error("EIO: terminal hung up");
    },
  };
  enterAltScreenWithMouse(stdout, proc);
  assert.doesNotThrow(() => proc.emit("SIGHUP"));
  assert.deepEqual(killed, [[99, "SIGHUP"]]);
});

for (const signal of process.platform === "win32" ? [] : ["SIGTERM", "SIGHUP"]) {
  test(`real process restores ?1006l/?1000l/?1049l on ${signal}`, async () => {
    const scrollUrl = new URL("../dist/scroll.mjs", import.meta.url).href;
    const script = [
      `import { enterAltScreenWithMouse } from ${JSON.stringify(scrollUrl)};`,
      `enterAltScreenWithMouse(process.stdout);`,
      `process.stderr.write("READY\\n");`,
      `setInterval(() => {}, 1000);`,
    ].join("\n");

    const child = spawn(process.execPath, ["--input-type=module", "-e", script], {
      cwd: fileURLToPath(new URL("..", import.meta.url)),
      stdio: ["ignore", "pipe", "pipe"],
    });

    let stdoutBuf = "";
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (d) => {
      stdoutBuf += d;
    });

    await new Promise((resolve, reject) => {
      let stderrBuf = "";
      child.stderr.setEncoding("utf8");
      child.stderr.on("data", (d) => {
        stderrBuf += d;
        if (stderrBuf.includes("READY")) resolve();
      });
      child.on("error", reject);
      child.on("exit", (code, sig) =>
        reject(new Error(`child exited early (code=${code}, sig=${sig}): ${stderrBuf}`)),
      );
    });

    const exitPromise = new Promise((resolve) => {
      child.once("exit", (code, sig) => resolve({ code, sig }));
    });
    child.kill(signal);
    const { sig } = await exitPromise;

    assert.equal(sig, signal);
    assert.ok(
      stdoutBuf.includes(ENTER_ALT_SCREEN_AND_MOUSE),
      `expected enter sequence in ${JSON.stringify(stdoutBuf)}`,
    );
    assert.ok(
      stdoutBuf.endsWith(LEAVE_ALT_SCREEN_AND_MOUSE),
      `expected leave sequence (?1006l/?1000l/?1049l) on ${signal}, got ${JSON.stringify(stdoutBuf)}`,
    );
  });
}
