const plugin = location.pathname.split('/')[3];
const base = `/api/plugin/${encodeURIComponent(plugin)}`;
export async function api(path, payload) {
  const response = await fetch(base + path, {credentials:'same-origin',cache:'no-store',headers:payload ? {'Content-Type':'application/json'} : {},method:payload ? 'POST':'GET',body:payload ? JSON.stringify(payload):undefined});
  if (!response.ok) throw Object.assign(new Error('request_failed'), {status: response.status});
  return response.json();
}

export function watchTasks(onUpdate, onDisconnect) {
  const url = new URL('/ws/plugin/' + encodeURIComponent(plugin) + '/tasks', location.href);
  url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  let socket, delay = 1000;
  function connect() {
    socket = new WebSocket(url);
    socket.onmessage = event => {
      delay = 1000;
      onUpdate(JSON.parse(event.data));
    };
    socket.onclose = ({code}) => {
      const authFailed = code === 4003;
      onDisconnect(authFailed);
      if (authFailed) return;
      setTimeout(connect, delay);
      delay = Math.min(delay * 2, 30000);
    };
  }
  connect();
  return id => {
    if (socket.readyState === WebSocket.OPEN) socket.send(id || '');
  };
}
