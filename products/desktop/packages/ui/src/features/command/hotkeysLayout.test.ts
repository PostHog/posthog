import { renderHook } from "@testing-library/react";
import { isHotkeyPressed, useHotkeys } from "react-hotkeys-hook";
import { afterEach, describe, expect, it, vi } from "vitest";
import { GLOBAL_HOTKEY_OPTIONS, SHORTCUTS } from "./keyboard-shortcuts";

// Regression guard for patches/react-hotkeys-hook.patch. Single-letter shortcuts must match the
// layout-aware event.key, not the physical event.code. On a Dvorak layout the key labelled "c"
// sits at the physical QWERTY-"I" slot (event.code "KeyI"), which used to trigger the "mod+i"
// Inbox shortcut and hijack Cmd+C.
function press(init: KeyboardEventInit): void {
  document.dispatchEvent(
    new KeyboardEvent("keydown", { bubbles: true, ...init }),
  );
}

describe("react-hotkeys-hook layout-aware matching", () => {
  it("fires mod+i when the logical key is i", () => {
    const onInbox = vi.fn();
    renderHook(() =>
      useHotkeys("mod+i", onInbox, { enableOnContentEditable: true }),
    );

    press({ key: "i", code: "KeyI", metaKey: true });

    expect(onInbox).toHaveBeenCalledTimes(1);
  });

  it("does not fire mod+i on a Dvorak Cmd+C that lands on the physical KeyI slot", () => {
    const onInbox = vi.fn();
    renderHook(() =>
      useHotkeys("mod+i", onInbox, { enableOnContentEditable: true }),
    );

    press({ key: "c", code: "KeyI", metaKey: true });

    expect(onInbox).not.toHaveBeenCalled();
  });
});

describe("settings shortcut", () => {
  afterEach(() => {
    // Clear the pressed-key set, including the intentionally unpaired keydown.
    window.dispatchEvent(new Event("blur"));
  });

  it("ignores a bare modifier after a keydown with an empty code", () => {
    const openSettings = vi.fn();
    renderHook(() =>
      useHotkeys(SHORTCUTS.SETTINGS, openSettings, GLOBAL_HOTKEY_OPTIONS),
    );

    press({ key: "a", code: "" });
    press({ key: "Shift", code: "ShiftRight", shiftKey: true });

    expect(openSettings).not.toHaveBeenCalled();
  });

  it.each([
    { key: ",", code: "Comma", ctrlKey: true, opens: true },
    { key: ",", code: "Comma", metaKey: true, opens: true },
    { key: ",", code: "KeyM", ctrlKey: true, opens: true }, // French AZERTY
    { key: ";", code: "Comma", ctrlKey: true, opens: false },
    { key: "w", code: "Comma", ctrlKey: true, opens: false },
    { key: "Unidentified", code: "Comma", ctrlKey: true, opens: true },
    { key: ",", code: "Comma", opens: false },
  ])("opens only for the modified comma key: %o", ({ opens, ...event }) => {
    const openSettings = vi.fn();
    renderHook(() =>
      useHotkeys(SHORTCUTS.SETTINGS, openSettings, GLOBAL_HOTKEY_OPTIONS),
    );

    press(event);

    expect(openSettings).toHaveBeenCalledTimes(opens ? 1 : 0);
  });

  it("opens settings without closing a tab on Dvorak Cmd+comma", () => {
    const openSettings = vi.fn();
    const closeTab = vi.fn();
    renderHook(() => {
      useHotkeys(SHORTCUTS.SETTINGS, openSettings, GLOBAL_HOTKEY_OPTIONS);
      useHotkeys(SHORTCUTS.CLOSE_TAB, closeTab, GLOBAL_HOTKEY_OPTIONS);
    });

    press({ key: ",", code: "KeyW", metaKey: true });

    expect(closeTab).not.toHaveBeenCalled();
    expect(openSettings).toHaveBeenCalledTimes(1);
  });

  it.each([
    { key: ",", code: "Comma", shifted: "<", opens: true },
    { key: ",", code: "KeyW", shifted: "<", opens: true },
    { key: ";", code: "Comma", shifted: ".", opens: false },
  ])("tracks the printed key when Ctrl is pressed last: %o", (event) => {
    const openSettings = vi.fn();
    const closeTab = vi.fn();
    renderHook(() => {
      useHotkeys(SHORTCUTS.SETTINGS, openSettings);
      useHotkeys(SHORTCUTS.CLOSE_TAB, closeTab);
    });

    press({ key: event.key, code: event.code });
    press({ key: "Control", code: "ControlLeft", ctrlKey: true });
    expect(openSettings).toHaveBeenCalledTimes(event.opens ? 1 : 0);
    expect(closeTab).not.toHaveBeenCalled();

    // Releasing the same physical key under Shift can produce a different glyph.
    document.dispatchEvent(
      new KeyboardEvent("keyup", {
        key: event.shifted,
        code: event.code,
        shiftKey: true,
      }),
    );
    expect(isHotkeyPressed(event.key === "," ? "comma" : event.key)).toBe(
      false,
    );
  });

  describe.each([
    { layout: "AZERTY", code: "Comma", shifted: ".", plain: ";" },
    { layout: "Dvorak", code: "KeyW", shifted: "<", plain: "," },
  ])("$layout punctuation", ({ code, shifted, plain }) => {
    it.each([false, true])(
      "releases Shift before Ctrl (repeat=%s)",
      (repeat) => {
        const openSettings = vi.fn();
        const closeTab = vi.fn();
        renderHook(() => {
          useHotkeys(SHORTCUTS.SETTINGS, openSettings);
          useHotkeys(SHORTCUTS.CLOSE_TAB, closeTab);
        });
        const control = { key: "Control", code: "ControlLeft" };

        press({ key: "Shift", code: "ShiftLeft", shiftKey: true });
        press({ key: shifted, code, shiftKey: true });
        document.dispatchEvent(
          new KeyboardEvent("keyup", { key: "Shift", code: "ShiftLeft" }),
        );
        if (repeat) press({ key: plain, code, repeat: true });

        press({ ...control, ctrlKey: true });
        const expectedOpens = repeat && plain === "," ? 1 : 0;
        expect(openSettings).toHaveBeenCalledTimes(expectedOpens);
        expect(closeTab).not.toHaveBeenCalled();

        document.dispatchEvent(new KeyboardEvent("keyup", control));
        document.dispatchEvent(
          new KeyboardEvent("keyup", { key: plain, code }),
        );
        press({ ...control, ctrlKey: true });
        expect(openSettings).toHaveBeenCalledTimes(expectedOpens);
        expect(closeTab).not.toHaveBeenCalled();
        for (const name of ["comma", "period", ";", "<", "w"]) {
          expect(isHotkeyPressed(name)).toBe(false);
        }
      },
    );
  });
});
