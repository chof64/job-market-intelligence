import { createParser } from "@openuidev/react-lang";
import { createTheme, openuiLibrary } from "@openuidev/react-ui";

const sharedTypography = {
  fontBody: "'Geist Variable', sans-serif",
  fontHeading: "'Geist Variable', sans-serif",
  fontLabel: "'Geist Variable', sans-serif",
  fontNumbers: "'Geist Variable', sans-serif",
  textBodyDefault: "400 15px/1.6 'Geist Variable', sans-serif",
  textBodyDefaultHeavy: "600 15px/1.6 'Geist Variable', sans-serif",
};

export const openuiLightTheme = createTheme({
  ...sharedTypography,
  background: "oklch(1 0 0)",
  textNeutralPrimary: "oklch(0.145 0 0)",
  textNeutralSecondary: "oklch(0.556 0 0)",
});

export const openuiDarkTheme = createTheme({
  ...sharedTypography,
  background: "oklch(0.145 0 0)",
  textNeutralPrimary: "oklch(0.985 0 0)",
  textNeutralSecondary: "oklch(0.708 0 0)",
});

const openuiParser = createParser(openuiLibrary.toJSONSchema(), openuiLibrary.root);

export function canRenderOpenUI(code: string): boolean {
  try {
    const parsed = openuiParser.parse(code);
    return parsed.root != null;
  } catch {
    return false;
  }
}

export { openuiLibrary };
