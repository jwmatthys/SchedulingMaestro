export interface ThemePalette {
  primary: string;
  accent: string;
  background: string;
  surface: string;
  text: string;
  textMuted: string;
  border: string;
  success: string;
  warning: string;
  error: string;
}

export const DEFAULT_THEME_PALETTE: Readonly<ThemePalette> = Object.freeze({
  primary: "#00666B",
  accent: "#872C55",
  background: "#F3F6F7",
  surface: "#FFFFFF",
  text: "#182534",
  textMuted: "#526272",
  border: "#7B8794",
  success: "#176B46",
  warning: "#875000",
  error: "#A12642",
});

export const DARK_THEME_PALETTE: Readonly<ThemePalette> = Object.freeze({
  primary: "#56C9CC",
  accent: "#E19BC8",
  background: "#101722",
  surface: "#1D2A38",
  text: "#F5F7FA",
  textMuted: "#B9C5D1",
  border: "#8295A9",
  success: "#70D9AA",
  warning: "#F3C77B",
  error: "#FF8B9A",
});

export const HIGH_CONTRAST_THEME_PALETTE: Readonly<ThemePalette> = Object.freeze({
  primary: "#80F6FF",
  accent: "#FFE273",
  background: "#000000",
  surface: "#0A0A0A",
  text: "#FFFFFF",
  textMuted: "#E6E6E6",
  border: "#FFFFFF",
  success: "#78FFAB",
  warning: "#FFD66B",
  error: "#FF9FAF",
});
