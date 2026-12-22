export function safeStorage(): Storage | null {
  try {
    const storage = window.localStorage;
    storage.setItem("__qp", "1");
    storage.removeItem("__qp");
    return storage;
  } catch {
    return null;
  }
}
