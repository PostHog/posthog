import type {
  McpAuthType,
  McpGatewayServer,
} from "@posthog/api-client/posthog-client";
import {
  type InstallFlowClient,
  type IOAuthCallback,
  installCustomWithOAuth,
  installTemplateWithOAuth,
  type OAuthCallbackResult,
} from "../mcp-servers/installFlow";

/** Personal credentials a member supplies when connecting to a gateway server. */
export interface GatewayConnectCredentials {
  authType: McpAuthType;
  apiKey: string;
  /** Optional OAuth client for providers without dynamic client registration. */
  clientId: string;
  clientSecret: string;
}

export const GATEWAY_CONNECT_DEFAULTS: GatewayConnectCredentials = {
  authType: "oauth",
  apiKey: "",
  clientId: "",
  clientSecret: "",
};

type GatewayConnectServer = Pick<
  McpGatewayServer,
  "template_id" | "template_auth_type" | "auth_type"
>;

/**
 * The auth mechanism a connection must use: catalog templates fix it, and a
 * custom server keeps the mechanism it was added with. Null only for custom
 * servers registered before that was recorded; the member then picks one.
 */
export function gatewayConnectAuthType(
  server: GatewayConnectServer,
): McpAuthType | null {
  if (server.auth_type) return server.auth_type;
  return server.template_id ? (server.template_auth_type ?? "oauth") : null;
}

/**
 * OAuth template connects need no input up front — the browser round-trip
 * collects the grant. Everything else must collect credentials before
 * installing: API-key servers ask for the member's own key, and custom OAuth
 * servers offer the optional client id and secret.
 */
export function gatewayConnectNeedsCredentials(
  server: GatewayConnectServer,
): boolean {
  return !server.template_id || gatewayConnectAuthType(server) !== "oauth";
}

/** Same decision for a catalog template with no gateway row yet. */
export function templateConnectNeedsCredentials(template: {
  auth_type?: McpAuthType;
}): boolean {
  return (template.auth_type ?? "oauth") !== "oauth";
}

export function canSubmitGatewayConnect(
  credentials: Pick<GatewayConnectCredentials, "authType" | "apiKey">,
): boolean {
  return credentials.authType !== "api_key" || credentials.apiKey.trim() !== "";
}

function memberApiKey(
  credentials: GatewayConnectCredentials,
): string | undefined {
  return credentials.authType === "api_key" && credentials.apiKey
    ? credentials.apiKey
    : undefined;
}

/** The backend materializes the gateway row of a template that has none yet. */
export async function connectGatewayTemplate(
  client: InstallFlowClient,
  oauth: IOAuthCallback,
  templateId: string,
  credentials: GatewayConnectCredentials = GATEWAY_CONNECT_DEFAULTS,
): Promise<OAuthCallbackResult> {
  return installTemplateWithOAuth(client, oauth, {
    template_id: templateId,
    api_key: memberApiKey(credentials),
  });
}

/**
 * Connect the caller's own credential to a gateway server. Honors the chosen
 * auth mechanism instead of assuming OAuth: API-key connects complete inline,
 * OAuth connects round-trip the host browser callback. A custom server is
 * named by its ID because a member may see only the origin of its URL.
 */
export async function connectGatewayServer(
  client: InstallFlowClient,
  oauth: IOAuthCallback,
  server: Pick<McpGatewayServer, "id" | "template_id" | "name" | "description">,
  credentials: GatewayConnectCredentials = GATEWAY_CONNECT_DEFAULTS,
): Promise<OAuthCallbackResult> {
  if (server.template_id) {
    return connectGatewayTemplate(
      client,
      oauth,
      server.template_id,
      credentials,
    );
  }
  return installCustomWithOAuth(client, oauth, {
    name: server.name,
    gateway_server_id: server.id,
    description: server.description,
    auth_type: credentials.authType,
    api_key: memberApiKey(credentials),
    client_id:
      credentials.authType === "oauth" && credentials.clientId.trim()
        ? credentials.clientId.trim()
        : undefined,
    client_secret:
      credentials.authType === "oauth" && credentials.clientSecret.trim()
        ? credentials.clientSecret.trim()
        : undefined,
  });
}
