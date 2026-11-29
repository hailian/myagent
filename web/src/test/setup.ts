import "@testing-library/jest-dom/vitest";

// vitest 的 jsdom 环境拿不到 localStorage（opaque origin 的 SecurityError 被
// populateGlobal 以 undefined own 属性遮蔽原型 getter）——api 客户端读写
// myagent.apiKey 需要它，缺失时垫内存实现。
function ensureLocalStorage(): void {
  if (typeof globalThis.localStorage !== "undefined") return;
  const store = new Map<string, string>();
  const shim: Storage = {
    get length() {
      return store.size;
    },
    clear: () => store.clear(),
    getItem: (key: string) => (store.has(key) ? (store.get(key) as string) : null),
    key: (index: number) => [...store.keys()][index] ?? null,
    removeItem: (key: string) => void store.delete(key),
    setItem: (key: string, value: string) => void store.set(key, String(value)),
  };
  Object.defineProperty(globalThis, "localStorage", { value: shim, configurable: true });
}
ensureLocalStorage();
