// Auto-detects whether the UI is running decoupled (e.g., port 5173 via iniciar.bat)
// or directly from FastAPI (port 8000). External views can override via ?api= and ?api_key=.
(() => {
  const params = new URLSearchParams(window.location.search);
  const queryApi = params.get("api");
  const queryKey = params.get("api_key");

  if (queryKey) {
    localStorage.setItem("todos_a_md_client_api_key", queryKey);
  }

  let apiBase = "";
  if (queryApi) {
    apiBase = queryApi.replace(/\/+$/, "");
  } else if (window.location.protocol === "file:") {
    apiBase = "http://127.0.0.1:8000";
  } else if (window.location.port && window.location.port !== "8000") {
    apiBase = `${window.location.protocol}//${window.location.hostname}:8000`;
  }

  window.TODOS_A_MD_CONFIG = {
    apiBase,
    getClientApiKey: () => localStorage.getItem("todos_a_md_client_api_key") || "",
  };
})();
