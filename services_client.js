/* services_client.js — deciding, in the browser, whether a service is reachable from
 * where you are reading, and what URL to open.
 *
 * The server cannot know this: the same service is reachable from the box and not from
 * your phone, or the other way round, depending on which address it binds. So the server
 * reports the bind set and the browser composes the URL from location.hostname.
 *
 * Kept in its own file, and exported for node, so the reachability matrix is unit-tested
 * rather than eyeballed.
 *
 * Rule:
 *   1. wildcard bind, or the current hostname is in the bind set  -> use the current host
 *   2. else if the Tailscale IP is in the bind set                 -> use the literal
 *      Tailscale IP (works from the box and from any Tailscale peer)
 *   3. else                                                        -> no link
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.ServicesClient = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var WILDCARD = ['*', '0.0.0.0', '::', '[::]'];

  function isWildcard(a) { return WILDCARD.indexOf(a) !== -1; }

  function isLoopback(a) {
    return a === 'localhost' || a === '::1' || a === '[::1]' || a.indexOf('127.') === 0;
  }

  /* currentHost: location.hostname. tailscaleIP: this box's Tailscale address. */
  function reach(svc, currentHost, tailscaleIP) {
    // A pinned URL is reachable by definition: it points somewhere that needs no port
    // on this box, so the bind rules below do not apply to it.
    if (svc.url) return { reachable: true, host: null, via: 'pinned' };
    if (svc.port === null || svc.port === undefined) {
      return { reachable: false, reason: 'no-port', label: 'No port' };
    }
    var binds = svc.binds || [];
    if (!binds.length) return { reachable: false, reason: 'unknown', label: 'Unknown' };

    var host = (currentHost || '').toLowerCase().replace(/^\[|\]$/g, '');
    var bindHosts = binds.map(function (b) { return b.toLowerCase().replace(/^\[|\]$/g, ''); });

    if (bindHosts.some(isWildcard)) return { reachable: true, host: currentHost, via: 'wildcard' };

    if (bindHosts.indexOf(host) !== -1) return { reachable: true, host: currentHost, via: 'exact' };

    // 'localhost', '127.0.0.1' and '::1' are the same place, but they are not the same
    // string. From the box the browser reports 'localhost' while a service usually binds
    // '127.0.0.1', so loopback has to be matched as a class or every loopback service
    // looks unreachable from the very machine it runs on.
    if (isLoopback(host) && bindHosts.some(isLoopback)) {
      return { reachable: true, host: currentHost, via: 'loopback' };
    }

    if (tailscaleIP && bindHosts.indexOf(tailscaleIP.toLowerCase()) !== -1) {
      return { reachable: true, host: tailscaleIP, via: 'tailscale-ip' };
    }

    if (bindHosts.every(isLoopback)) return { reachable: false, reason: 'local-only', label: 'Local only' };
    // Tailscale's CGNAT range is 100.64.0.0/10; used only to word the failure.
    if (bindHosts.every(function (b) { return b.indexOf('100.64.') === 0 || b.indexOf('fd') === 0; })) {
      // ...but a concrete Tailscale address (v4 or v6 ULA) is routable from the box and
      // from any peer, so offer it literally rather than calling the row dead.
      var lit = literalBind(svc);
      if (lit) return { reachable: true, host: lit, via: 'literal' };
      return { reachable: false, reason: 'tailscale-only', label: 'Tailscale only' };
    }
    return { reachable: false, reason: 'other-bind', label: 'Not reachable here' };
  }

  /* Last resort: none of the hostname rules matched, but the service listens on a
   * concrete address of this machine (e.g. the Tailscale IPv6 ULA). That address is
   * routable from the box and from any Tailscale peer, so offer it literally. */
  function literalBind(svc) {
    var binds = (svc.binds || []).map(function (b) { return b.toLowerCase(); });
    for (var i = 0; i < binds.length; i++) {
      var b = binds[i];
      if (isWildcard(b) || isLoopback(b)) continue;
      return b.indexOf(':') !== -1 && b[0] !== '[' ? '[' + b + ']' : b;
    }
    return null;
  }

  function url(svc, currentHost, tailscaleIP) {
    // A pinned extra can carry an explicit absolute URL (an off-box service with no
    // port on this machine). That wins over any composition.
    if (svc.url) return svc.url;
    var r = reach(svc, currentHost, tailscaleIP);
    if (!r.reachable) {
      var lit = literalBind(svc);          // concrete-address fallback, see above
      if (lit) return (svc.tls ? 'https' : 'http') + '://' + lit + ':' + svc.port + (svc.path || '/');
      return null;
    }
    var h = r.host.indexOf(':') !== -1 && r.host[0] !== '[' ? '[' + r.host + ']' : r.host;
    var proto = svc.tls ? 'https' : 'http';
    var path = svc.path || '/';
    return proto + '://' + h + ':' + svc.port + (path[0] === '/' ? path : '/' + path);
  }

  /* The default view is things you can actually open; plumbing stays one toggle away. */
  function visible(svc, showInternal) {
    if (showInternal) return true;
    return svc.kind === 'web' || svc.kind === 'api';
  }

  return { reach: reach, url: url, visible: visible, isWildcard: isWildcard, isLoopback: isLoopback };
});