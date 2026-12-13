import { describe, expect, test } from "bun:test";
import type { ActionEvent } from "@openuidev/react-lang";

import {
  canRenderOpenUI,
  formatOpenUIActionPrompt,
  normalizeOpenUICode,
} from "./openui";

describe("normalizeOpenUICode", () => {
  test("rewrites single-argument root Stack to Card", () => {
    const input = 'root = Stack([hdr, body])\nhdr = CardHeader("Title")\nbody = TextContent("Hi")';
    expect(normalizeOpenUICode(input)).toBe(
      'root = Card([hdr, body])\nhdr = CardHeader("Title")\nbody = TextContent("Hi")',
    );
  });

  test("leaves multi-argument root Stack untouched", () => {
    const input = 'root = Stack([body], "row")\nbody = TextContent("Hi")';
    expect(normalizeOpenUICode(input)).toBe(input);
  });
});

describe("canRenderOpenUI", () => {
  test("accepts valid Card and normalized single-argument Stack", () => {
    expect(canRenderOpenUI('root = Card([t])\nt = TextContent("Hello")')).toBe(true);
    expect(canRenderOpenUI('root = Stack([t])\nt = TextContent("Hello")')).toBe(true);
  });

  test("rejects empty Card, plain markdown, mid-program syntax breaks, and named-arg headers", () => {
    expect(canRenderOpenUI("root = Card([])")).toBe(false);
    expect(canRenderOpenUI("Hello world\n\n- bullet item")).toBe(false);
    expect(
      canRenderOpenUI(
        'root = Card([h, b, t])\nh = CardHeader("Hi")\nb = CardHeader("broken\nt = TextContent("after")',
      ),
    ).toBe(false);
    expect(
      canRenderOpenUI('root = Card([h])\nh = CardHeader(title: "Hi", subtitle: "Sub")'),
    ).toBe(false);
  });

  test("accepts harmless trailing extra arguments on valid nodes", () => {
    const twoCardItemsExtraArg = [
      "root = Card([hdr, cards])",
      'hdr = CardHeader("Salary")',
      "cards = SnippetCardBlock([c1, c2])",
      'c1 = SnippetCardItem("a", IconText(Icon("clock", "time"), "neutral", "m", "Hourly"), BoldText("number", "$65"), "extra")',
      'c2 = SnippetCardItem("b", IconText(Icon("calendar", "time"), "neutral", "m", "Annual"), BoldText("number", "$135k"), "extra")',
    ].join("\n");

    expect(canRenderOpenUI(twoCardItemsExtraArg)).toBe(true);
    expect(
      canRenderOpenUI('root = Card([t])\nt = TextContent("Hi", "default", "extra")'),
    ).toBe(true);
  });

  test("allows partial recovery when a single sibling component is unknown", () => {
    const partial = [
      "root = Card([h, bad, t])",
      'h = CardHeader("Hi")',
      'bad = NonExistentWidget("x")',
      't = TextContent("ok")',
    ].join("\n");

    expect(canRenderOpenUI(partial)).toBe(true);
  });
});

describe("formatOpenUIActionPrompt", () => {
  test("formats form submissions including local Dates and ranges without UTC day shift", () => {
    const event: ActionEvent = {
      type: "continue_conversation",
      humanFriendlyMessage: "Convert salary",
      params: {},
      formName: "salary-calc",
      formState: {
        "salary-calc": {
          amount: { value: "65", componentType: "Input" },
          "from-period": { value: "hourly", componentType: "Chips" },
          "hours-per-week": { value: [40], componentType: "Slider" },
          benefits: { value: { remote: true, health: false }, componentType: "CheckBoxGroup" },
          "start-date": { value: new Date(2026, 11, 15, 0, 30, 0), componentType: "DatePicker" },
          "window-range": {
            value: {
              from: new Date(2026, 11, 15, 0, 0, 0),
              to: new Date(2026, 11, 22, 0, 0, 0),
            },
            componentType: "DatePicker",
          },
          blank: { value: "   ", componentType: "Input" },
        },
      },
    };

    expect(formatOpenUIActionPrompt(event)).toBe(
      [
        "Convert salary",
        "",
        "- amount: 65",
        "- from period: hourly",
        "- hours per week: 40",
        "- benefits: remote",
        "- start date: 2026-12-15",
        "- window range: 2026-12-15 to 2026-12-22",
      ].join("\n"),
    );
  });

  test("formats card-block selection context cleanly", () => {
    const event: ActionEvent = {
      type: "continue_conversation",
      humanFriendlyMessage: "Tell me more",
      params: {
        context:
          'Selected item: {"itemIndex":3,"itemId":"annual","itemTitle":"Annual Pay","itemValue":"$135,200"}',
      },
    };

    expect(formatOpenUIActionPrompt(event)).toBe("Tell me more: Annual Pay ($135,200)");
  });

  test("returns null for open_url events", () => {
    const event: ActionEvent = {
      type: "open_url",
      humanFriendlyMessage: "",
      params: { url: "https://example.com" },
    };

    expect(formatOpenUIActionPrompt(event)).toBeNull();
  });
});
