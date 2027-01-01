import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it, vi } from "vitest";
import { DARK_THEME_PALETTE, DEFAULT_THEME_PALETTE, HIGH_CONTRAST_THEME_PALETTE } from "./ThemePalette";
import { parseThemePalettePng } from "./pngPalette";
import { activateTheme, initializeTheme } from "./themeRuntime";
import type { BuiltInThemeId } from "./themeRuntime";
import { validateThemeAccessibility } from "./themeValidation";

const defaultPng = new Uint8Array(readFileSync(join(process.cwd(), "src", "theme", "maestro-daylight.png")));
const darkPng = new Uint8Array(readFileSync(join(process.cwd(), "src", "theme", "maestro-midnight.png")));
const highContrastPng = new Uint8Array(readFileSync(join(process.cwd(), "src", "theme", "maestro-high-contrast.png")));

describe("theme runtime", () => {
  it("loads the built-in PNG themes and validates their accessibility", () => {
    expect(parseThemePalettePng(defaultPng)).toEqual(DEFAULT_THEME_PALETTE);
    expect(parseThemePalettePng(darkPng)).toEqual(DARK_THEME_PALETTE);
    expect(parseThemePalettePng(highContrastPng)).toEqual(HIGH_CONTRAST_THEME_PALETTE);
    expect(validateThemeAccessibility(DEFAULT_THEME_PALETTE)).toEqual([]);
    expect(validateThemeAccessibility(DARK_THEME_PALETTE)).toEqual([]);
    expect(validateThemeAccessibility(HIGH_CONTRAST_THEME_PALETTE)).toEqual([]);
  });

  it("initializes with the daylight palette when no preference is saved", async () => {
    const setProperty = vi.fn();
    const setAttribute = vi.fn();
    const loadPng = vi.fn(async () => defaultPng);
    const result = await initializeTheme({
      readPreference: () => null,
      loadPng,
      target: { setProperty },
      root: { setAttribute },
    });

    expect(loadPng).toHaveBeenCalledWith("default");
    expect(result).toEqual({ selection: { id: "default" }, palette: DEFAULT_THEME_PALETTE, source: "loaded" });
    expect(setProperty).toHaveBeenCalledWith("--theme-primary", DEFAULT_THEME_PALETTE.primary);
    expect(setAttribute).toHaveBeenCalledWith("data-theme-scheme", "light");
  });

  it("activates and persists the dark theme using only the ten base variables", async () => {
    const setProperty = vi.fn();
    const setAttribute = vi.fn();
    const writePreference = vi.fn();
    const loadPng = vi.fn(async (id: BuiltInThemeId) => id === "dark" ? darkPng : defaultPng);

    await expect(activateTheme(
      { id: "dark" },
      { loadPng, target: { setProperty }, root: { setAttribute }, writePreference },
    )).resolves.toEqual({ selection: { id: "dark" }, palette: DARK_THEME_PALETTE });

    expect(loadPng).toHaveBeenCalledWith("dark");
    expect(setProperty).toHaveBeenCalledTimes(10);
    expect(setProperty).toHaveBeenCalledWith("--theme-background", DARK_THEME_PALETTE.background);
    expect(setAttribute).toHaveBeenCalledWith("data-theme-scheme", "dark");
    expect(JSON.parse(writePreference.mock.calls[0][0])).toEqual({ version: 1, id: "dark" });
  });

  it("restores the saved built-in theme after a new runtime initialization", async () => {
    localStorage.clear();
    const loadPng = vi.fn(async (id: BuiltInThemeId) => id === "dark" ? darkPng : defaultPng);
    await activateTheme({ id: "dark" }, { loadPng });

    const setProperty = vi.fn();
    const setAttribute = vi.fn();
    const restored = await initializeTheme({ loadPng, target: { setProperty }, root: { setAttribute } });

    expect(restored.selection).toEqual({ id: "dark" });
    expect(restored.palette).toEqual(DARK_THEME_PALETTE);
    expect(setAttribute).toHaveBeenCalledWith("data-theme-scheme", "dark");
  });

  it("loads, persists, and restores the high contrast theme", async () => {
    localStorage.clear();
    const fetchMock = vi.fn<typeof fetch>().mockImplementation(async () => new Response(highContrastPng));
    vi.stubGlobal("fetch", fetchMock);
    try {
      const active = await activateTheme({ id: "high-contrast" });
      expect(active.palette).toEqual(HIGH_CONTRAST_THEME_PALETTE);
      expect(fetchMock.mock.calls[0][0]).toContain("maestro-high-contrast.png");

      const restored = await initializeTheme();
      expect(restored.selection).toEqual({ id: "high-contrast" });
      expect(restored.palette).toEqual(HIGH_CONTRAST_THEME_PALETTE);
      expect(document.documentElement.getAttribute("data-theme-scheme")).toBe("dark");
    } finally {
      vi.unstubAllGlobals();
      localStorage.clear();
    }
  });

  it("restores a custom palette from local persistence without reopening its PNG", async () => {
    localStorage.clear();
    await activateTheme({ id: "custom", palette: DEFAULT_THEME_PALETTE });

    const loadPng = vi.fn();
    const restored = await initializeTheme({ loadPng });

    expect(restored.selection).toEqual({ id: "custom", palette: DEFAULT_THEME_PALETTE });
    expect(restored.palette).toEqual(DEFAULT_THEME_PALETTE);
    expect(loadPng).not.toHaveBeenCalled();
  });

  it("rejects invalid PNG data without persisting or applying it", async () => {
    const setProperty = vi.fn();
    const writePreference = vi.fn();
    await expect(activateTheme(
      { id: "dark" },
      {
        loadPng: async () => new Uint8Array([1, 2, 3]),
        target: { setProperty },
        writePreference,
      },
    )).rejects.toThrow(/valid PNG/);
    expect(setProperty).not.toHaveBeenCalled();
    expect(writePreference).not.toHaveBeenCalled();
  });

  it("falls back to the default palette when a saved custom palette is invalid", async () => {
    const reportWarning = vi.fn();
    const restored = await initializeTheme({
      readPreference: () => JSON.stringify({
        version: 1,
        id: "custom",
        palette: { ...DEFAULT_THEME_PALETTE, text: "#FFFFFF" },
      }),
      loadPng: async () => defaultPng,
      reportWarning,
    });

    expect(restored.source).toBe("fallback");
    expect(restored.selection).toEqual({ id: "default" });
    expect(restored.palette).toEqual(DEFAULT_THEME_PALETTE);
    expect(reportWarning).toHaveBeenCalledWith(expect.objectContaining({
      code: "THEME_LOAD_FALLBACK",
      causeCode: "THEME_ACCESSIBILITY_INVALID",
    }));
  });
});
