// Plain-language reasons for a failed upload. No DOM access, so Node can test it (tests/js/).
(function (root) {
  var SIGNED_OUT = "your sign-in has expired. Reload this page, sign in again, then upload the file again.";

  // The state of the login session, from a quick request made before each file is sent.
  function explainSession(state) {
    switch (state) {
      case "expired":
        return SIGNED_OUT;
      case "forbidden":
        return "your account is not allowed to upload here. Ask the admin to add it to the users group.";
      case "server":
        return "the server is unavailable, or restarting. Try again in a minute.";
      case "unreachable":
        return "the server could not be reached. Check your VPN or network connection, then try again.";
      default:
        return "";
    }
  }

  // What came back after the file was sent: an HTTP status (0 when the connection failed) and any JSON body.
  function explainStatus(status, body) {
    if (body && body.error) return body.error; // the app's own reason, such as "not a valid media file"
    if (status >= 200 && status < 300) {
      return "the answer did not come from Uploadarr, so you were probably signed out. Reload the page and try again.";
    }
    if (status === 0) {
      return "the connection dropped before the server answered. Your sign-in may have expired or the server may " +
        "have restarted: reload the page (sign in if asked) and upload the file again.";
    }
    if (status === 401) return SIGNED_OUT;
    if (status === 403) {
      return "access was denied. If you were signed out, reload the page to sign in again; otherwise ask the admin for access.";
    }
    if (status === 413) return "the file is too large for the server, or for the proxy in front of it.";
    if (status === 502 || status === 503 || status === 504) return explainSession("server");
    if (status >= 500) return "the server hit an error (" + status + "). Try again; if it keeps happening, tell the admin.";
    return "the server answered with status " + status + ".";
  }

  var api = { explainSession: explainSession, explainStatus: explainStatus };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.UploadarrMessages = api;
})(typeof window !== "undefined" ? window : globalThis);
