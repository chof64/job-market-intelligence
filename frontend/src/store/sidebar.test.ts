import { beforeEach, describe, expect, test } from "bun:test";

import { loadSidebarCollapsed, saveSidebarCollapsed } from "./sidebar";

function installMemoryStorage() {
  const store = new Map<string, string>();
  const storage = {
    getItem: (key: string) => (store.has(key) ? store.get(key)! : null),
    setItem: (key: string, value: string) => {
      store.set(key, value);
    },
    removeItem: (key: string) => {
      store.delete(key);
    },
    clear: () => store.clear(),
    get length() {
      return store.size;
    },
    key: (index: number) => [...store.keys()][index] ?? null,
  };
  Object.defineProperty(globalThis, "localStorage", {
    value: storage,
    writable: true,
    configurable: true,
  });
  return store;
}

let store: Map<string, string>;
beforeEach(() => {
  store = installMemoryStorage();
});

describe("sidebar collapsed preference", () => {
  test("defaults to expanded", () => {
    expect(loadSidebarCollapsed()).toBe(false);
  });

  test("treats unexpected values as expanded", () => {
    store.set("jmi:sidebar-collapsed:v1", "yes");
    expect(loadSidebarCollapsed()).toBe(false);
  });

  test("round-trips the collapsed flag", () => {
    saveSidebarCollapsed(true);
    expect(loadSidebarCollapsed()).toBe(true);
    saveSidebarCollapsed(false);
    expect(loadSidebarCollapsed()).toBe(false);
  });
});
