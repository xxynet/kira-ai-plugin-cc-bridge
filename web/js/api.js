const plugin = location.pathname.split('/')[3];
const base = `/api/plugin/${encodeURIComponent(plugin)}`;
export async function api(path, payload) {
  const response = await fetch(base + path, {credentials:'same-origin',cache:'no-store',headers:payload ? {'Content-Type':'application/json'} : {},method:payload ? 'POST':'GET',body:payload ? JSON.stringify(payload):undefined});
  if (!response.ok) throw Object.assign(new Error('request_failed'), {status: response.status});
  return response.json();
}
