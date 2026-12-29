/**
 * Pure text-editing helpers for the TUI inputs, tested without Ink.
 *
 * JavaScript strings are UTF-16, so `slice(0, -1)` removes one code unit,
 * not one character: backspacing an emoji (a surrogate pair) would leave
 * half of it behind as a lone surrogate. Removing the last code point
 * keeps backspace behaving the way the person typing expects.
 */

/** The text with its last Unicode code point removed ("" stays ""). */
export function removeLastCodePoint(text: string): string {
  const points = Array.from(text);
  points.pop();
  return points.join("");
}

interface Composer {
  text: string;
  /** UTF-16 offset, always at a code point boundary. */
  cursor: number;
}

type Edit =
  | "left"
  | "right"
  | "backspace"
  | "delete"
  | "deleteWord"
  | { insert: string }
  | { replace: string };

export function editComposer({ text, cursor }: Composer, edit: Edit): Composer {
  if (typeof edit === "object" && "replace" in edit) {
    return { text: edit.replace, cursor: edit.replace.length };
  }

  const before = text.slice(0, cursor);
  const after = text.slice(cursor);
  if (typeof edit === "object") {
    return { text: before + edit.insert + after, cursor: cursor + edit.insert.length };
  }

  if (edit === "right" || edit === "delete") {
    const next = after.replace(/^./su, "");
    return edit === "right"
      ? { text, cursor: text.length - next.length }
      : { text: before + next, cursor };
  }

  const prefix = edit === "deleteWord"
    ? before.replace(/\s*\S+\s*$/, "")
    : removeLastCodePoint(before);
  return { text: edit === "left" ? text : prefix + after, cursor: prefix.length };
}

export interface InkInputEmitter {
  prependListener(event: "input", listener: (raw: string) => void): unknown;
  off?(event: "input", listener: (raw: string) => void): unknown;
  removeListener?(event: "input", listener: (raw: string) => void): unknown;
}

export interface TerminalBackspaceTracker {
  /** True when Ink's private input emitter is available and attached. */
  readonly supported: boolean;
  /** Resolve an Ink backspace/delete key event to backward or forward deletion. */
  resolveDeleteAction(key: { backspace?: boolean; delete?: boolean }): "backspace" | "delete";
  /** Detach any listener installed on the emitter. */
  dispose(): void;
}

export function hasInkInputEmitter(value: unknown): value is InkInputEmitter {
  if (typeof value !== "object" || value === null) return false;
  const candidate = value as Partial<InkInputEmitter>;
  return (
    typeof candidate.prependListener === "function" &&
    (typeof candidate.off === "function" || typeof candidate.removeListener === "function")
  );
}

/**
 * Feature-detect Ink's private `internal_eventEmitter` so the composer can
 * tell terminal Backspace (DEL, `\x7f`) apart from forward Delete (CSI 3~)
 * without crashing if a future Ink release changes or removes that API.
 *
 * When the private emitter is unavailable, degrades gracefully by treating
 * both `key.backspace` and `key.delete` as `"backspace"`, preserving ordinary
 * backspacing rather than silently turning Backspace into forward Delete.
 */
export function createTerminalBackspaceTracker(
  emitter: unknown,
): TerminalBackspaceTracker {
  if (!hasInkInputEmitter(emitter)) {
    return {
      supported: false,
      resolveDeleteAction: () => "backspace",
      dispose: () => {},
    };
  }
  let lastWasTerminalBackspace = false;
  const remember = (raw: string) => {
    lastWasTerminalBackspace = raw === "\x7f";
  };
  emitter.prependListener("input", remember);
  return {
    supported: true,
    resolveDeleteAction: (key) =>
      key.backspace || lastWasTerminalBackspace ? "backspace" : "delete",
    dispose: () => {
      if (typeof emitter.off === "function") {
        emitter.off("input", remember);
      } else {
        emitter.removeListener?.("input", remember);
      }
    },
  };
}
