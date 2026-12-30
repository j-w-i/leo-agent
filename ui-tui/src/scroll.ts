/**
 * Transcript scrolling math (T3).
 *
 * The transcript is a list of rendered lines inside a fixed-height box. These
 * helpers clamp an offset to the real range, decide whether the view is
 * pinned to the newest line, and place the scrollbar thumb. All pure, so the
 * edge cases (empty transcript, one line, page at the bottom) are tested
 * without a terminal.
 */

export interface Viewport {
  offset: number;
  maxOffset: number;
  height: number;
  total: number;
}

export interface Scrollbar {
  track: number;
  thumbStart: number;
  thumbSize: number;
}

function clampInt(value: number, low: number, high: number): number {
  const number = Number.isFinite(value) ? Math.trunc(value) : low;
  return Math.max(low, Math.min(number, high));
}

export function viewport(total: number, height: number, offset: number): Viewport {
  const lines = Math.max(0, Math.trunc(total) || 0);
  const visible = Math.max(1, Math.trunc(height) || 1);
  const maxOffset = Math.max(0, lines - visible);
  return {
    total: lines,
    height: visible,
    maxOffset,
    offset: clampInt(offset, 0, maxOffset),
  };
}

/** The offset after one page key, clamped to the real range. */
export function scrollBy(
  total: number,
  height: number,
  offset: number,
  delta: number,
): number {
  const view = viewport(total, height, offset);
  return clampInt(view.offset + (Number.isFinite(delta) ? Math.trunc(delta) : 0), 0, view.maxOffset);
}

export function bottomOffset(total: number, height: number): number {
  return viewport(total, height, Number.MAX_SAFE_INTEGER).offset;
}

export function isPinned(total: number, height: number, offset: number): boolean {
  const view = viewport(total, height, offset);
  return view.offset >= view.maxOffset;
}

/**
 * Thumb geometry in line coordinates, or null when everything fits.
 *
 * The thumb is at least one cell (a huge transcript must still show a grip)
 * and travels over the space the track leaves for it.
 */
export function scrollbar(
  total: number,
  height: number,
  offset: number,
): Scrollbar | null {
  const view = viewport(total, height, offset);
  if (view.total <= view.height) return null;
  const track = view.height;
  const thumbSize = Math.max(1, Math.round((view.height / view.total) * track));
  const travel = Math.max(0, track - thumbSize);
  const thumbStart =
    view.maxOffset === 0 ? 0 : Math.round((view.offset / view.maxOffset) * travel);
  return { track, thumbStart, thumbSize };
}

/**
 * The entries intersecting a line window.
 *
 * Heights are per entry (a wrapped logical line can be several terminal
 * lines), so slicing by array index would show the wrong window. An entry
 * that straddles an edge is included whole: its height is small and the
 * alternative is cutting text mid-word.
 */
export function sliceLines<T extends { height: number }>(
  lines: T[],
  offset: number,
  height: number,
): T[] {
  const start = Math.max(0, Math.trunc(offset) || 0);
  const end = start + Math.max(1, Math.trunc(height) || 1);
  const out: T[] = [];
  let cursor = 0;
  for (const line of lines) {
    const span = Math.max(1, Math.trunc(line.height) || 1);
    const next = cursor + span;
    if (next > start && cursor < end) out.push(line);
    cursor = next;
    if (cursor >= end) break;
  }
  return out;
}

export const WHEEL_LINES = 3;

// SGR mouse sequences arrive either raw (`\x1b[<b;x;yM`) or with Ink's leading
// ESC stripped on the first event (`[<b;x;yM`).
const SGR_MOUSE_CHUNK = /^(?:\u001b?\[<\d+;\d+;\d+[Mm])+$/;
const SGR_MOUSE_EVENT = /\u001b?\[<(\d+);\d+;\d+([Mm])/g;

/** True when the entire chunk is one or more SGR mouse sequences. */
export function isMouseInput(chunk: string): boolean {
  return Boolean(chunk) && SGR_MOUSE_CHUNK.test(chunk);
}

/**
 * Net transcript line delta for SGR mouse-wheel events in a chunk, or null
 * when the chunk has no vertical wheel events (or is not a valid SGR mouse
 * chunk). Wheel up (button 64, with any modifier bits) returns -3 per tick;
 * wheel down (button 65) returns +3 per tick. Clicks, drags, releases,
 * horizontal wheel, and malformed sequences return null.
 */
export function wheelDelta(chunk: string): number | null {
  if (!isMouseInput(chunk)) return null;
  let delta = 0;
  let sawWheel = false;
  for (const match of chunk.matchAll(SGR_MOUSE_EVENT)) {
    const button = Number(match[1]);
    const kind = match[2];
    if (kind !== "M") continue;
    // Bit 6 (64) marks wheel events; bit 5 (32) marks motion/drag.
    // Bits 2..4 (4/8/16) are Shift/Meta/Ctrl; bits 0..1 are direction (0=up, 1=down).
    if ((button & 64) === 0 || (button & 32) !== 0) continue;
    const direction = button & 3;
    if (direction === 0) {
      delta -= WHEEL_LINES;
      sawWheel = true;
    } else if (direction === 1) {
      delta += WHEEL_LINES;
      sawWheel = true;
    }
  }
  return sawWheel ? delta : null;
}

export const ENTER_ALT_SCREEN_AND_MOUSE = "\u001b[?1049h\u001b[H\u001b[?1000h\u001b[?1006h";
export const LEAVE_ALT_SCREEN_AND_MOUSE = "\u001b[?1006l\u001b[?1000l\u001b[?1049l";

export interface TerminalProcessLike {
  pid: number;
  platform?: string;
  on(event: string, listener: (...args: unknown[]) => void): unknown;
  off(event: string, listener: (...args: unknown[]) => void): unknown;
  kill(pid: number, signal?: NodeJS.Signals | number): unknown;
}

/**
 * Enter alternate screen + SGR mouse reporting and guarantee restoration on
 * normal unmount, `process` exit, `SIGTERM`, and `SIGHUP` (SSH/tmux disconnect).
 * Signal handlers restore synchronously, detach themselves, and re-raise the
 * signal so the process exits with its original signal status.
 */
export function enterAltScreenWithMouse(
  stdout: { write(chunk: string): unknown },
  proc: TerminalProcessLike = process,
): () => void {
  let restored = false;
  let detached = false;

  const restore = () => {
    if (restored) return;
    restored = true;
    try {
      stdout.write(LEAVE_ALT_SCREEN_AND_MOUSE);
    } catch {
      // On SSH/tmux disconnect (SIGHUP) stdout may already be closed (EPIPE/EIO).
    }
  };

  const signals: NodeJS.Signals[] =
    (proc.platform ?? process.platform) === "win32"
      ? ["SIGTERM"]
      : ["SIGTERM", "SIGHUP"];

  const signalHandlers = new Map<NodeJS.Signals, () => void>();

  const detach = () => {
    if (detached) return;
    detached = true;
    proc.off("exit", restore);
    for (const [signal, handler] of signalHandlers) {
      proc.off(signal, handler);
    }
  };

  for (const signal of signals) {
    const handler = () => {
      restore();
      detach();
      proc.kill(proc.pid, signal);
    };
    signalHandlers.set(signal, handler);
    proc.on(signal, handler);
  }

  proc.on("exit", restore);
  try {
    stdout.write(ENTER_ALT_SCREEN_AND_MOUSE);
  } catch {
    // Ignore write failure on an already-closed stream.
  }

  return () => {
    detach();
    restore();
  };
}
