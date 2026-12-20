// Offline API fixture. Static requests still load the candidate's real assets.
(() => {
  const { character, locations } = window.placeFixtures;
  const move = { task_id: 101, task_type: "MOVE", status: "planned", source: "player" };
  let pending = false;
  const nativeFetch = window.fetch.bind(window);
  const json = (body, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { "content-type": "application/json" },
  });
  window.placeNetwork = [];
  window.fetch = async (input, init = {}) => {
    const url = new URL(typeof input === "string" ? input : input.url, location.href);
    const path = url.pathname;
    const method = (init.method || "GET").toUpperCase();
    if (url.origin !== location.origin) throw Error(`Unexpected external fetch: ${url}`);
    if (path.startsWith("/static/") && method === "GET") return nativeFetch(input, init);
    const body = init.body ? JSON.parse(init.body) : null;
    window.placeNetwork.push({ method, path, body });

    if (method === "POST") {
      if (path === "/visual/scenes") return json({ detail: "Flux unavailable" }, 503);
      if (path === "/actions") {
        pending = true;
        return json(move, 201);
      }
    } else if (method === "GET") {
      if (path === "/auth/me") return json({ id: 1, username: "test", role: "player" });
      if (path === "/characters/by-user/1") return json([character]);
      if (path === "/characters/1") return json(character);
      if (path === "/characters/1/tasks") {
        return json({ planned: pending ? [move] : [], active: [], recent_terminal: [] });
      }
      if (path === "/actions/101" && pending) return json(move);
      if (path === "/world") return json({ id: 1, seed: 1, game_timestamp: 1500, day: 2 });
      if (path === "/weather") return json({ enabled: false });
      if (path === "/locations") return json(locations);
      if (path === "/world/events" || path === "/characters/1/relationships") return json([]);
    }
    return json({ detail: `Unexpected fixture request: ${method} ${path}` }, 404);
  };
})();
