// The private rack has an opaque origin. Its view preferences live in the frame for its lifetime.
if (globalThis.origin === 'null' && globalThis.location.pathname === '/private-rack.html') {
  for (const name of ['localStorage', 'sessionStorage']) {
    const values = new Map<string, string>()
    const storage: Storage = {
      get length() { return values.size },
      key: (index: number) => [...values.keys()][index] ?? null,
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => { values.set(key, String(value)) },
      removeItem: (key: string) => { values.delete(key) },
      clear: () => { values.clear() },
    }
    Object.defineProperty(globalThis, name, { value: storage })
  }
}
