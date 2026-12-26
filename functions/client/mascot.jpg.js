import { proxyRequest, handleOptions } from "../_proxy.js";

export async function onRequest(context) {
  if (context.request.method === "OPTIONS") {
    return handleOptions(context);
  }
  return proxyRequest(context);
}
