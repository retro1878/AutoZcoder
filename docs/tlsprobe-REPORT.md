# OpenCode free-tier client gate — TLS fingerprint probe (2026-12-20)

## Setup
- Box: 167.235.243.103 (Hetzner). MainPID/NRestarts: 614464/0 before and after.
- Endpoint under test: POST https://opencode.ai/inference/openai/v1/chat/completions (chat; allowance-bearing). Catalog (GET /inference/v1/models) was NOT gated (curl got 200/h2) — unusable for gate discrimination.
- Same request for all chat rows: OpenCode-shaped headers (authorization Bearer public, user-agent opencode/latest/2.6.6/cli, x-opencode-client cli, ses_ ids, x-opencode-project, b3/traceparent) + identical JSON body (model big-pickle, 1 msg, stream false). Direct box IP.

## Matrix (client × endpoint)
| # | client | endpoint | status | err type | http | ms | JA3 md5 | ALPN | note |
|---|---|---|---:|---|---|---:|---|---|---|
| 1 | curl/OpenSSL | GET /models | 200 | - | h2 | 291 | (not captured) | h2,http/1.1 | catalog not gated |
| 2 | Bun fetch (/root/.bun/bin/bun) | POST chat | 200 | - | h1.1 | 2646 | 98f7ade28fdbea56951611c3de429820 | http/1.1 | SUCCESS (stream carried on h1.1 conn) |
| 3 | curl h2 (OpenSSL) | POST chat | 429 | FreeUsageLimitError | h2 | 155 | a05612f18e1a3af31c5048719da86fae | h2,http/1.1 | same headers/body as #2 |
| 4 | curl --http1.1 (OpenSSL) | POST chat | 429 | FreeUsageLimitError | 1.1 | 136 | a05612f18e1a3af31c5048719da86fae* | http/1.1 | *same ciphers/exts/groups/sigalgs as #3; ALPN differs only |
| 5 | python-httpx | GET /models | 200 | - | 1.1 | 357 | 121f9071c8cfe8a034b5cb1fd248bf34 | http/1.1 | control (catalog) |
| 6 | curl_cffi impersonate=chrome | GET /models | 200 | - | h2 | 307 | 3e7a0236ac8ddcee075fee180f928ba7 | h2,http/1.1 | control (catalog) |
| 7 | tls-client attempt | (pcap only) | ? | ? | ? | - | not captured | - | python failed to run; opencode.ai SNI seen in pcap; count as 1 req uncertainty |
| 8 | curl_cffi impersonate=chrome | POST chat | 429 | FreeUsageLimitError | h2 | 154 | 3e7a0236ac8ddcee075fee180f928ba7 | h2,http/1.1 | |
| 9 | Bun fetch | POST chat | 200 | - | h1.1 | 1612 | 98f7ade28fdbea56951611c3de429820 | http/1.1 | confirms allowance still present after #3/#4/#8 429s |
| 10 | python-httpx | POST chat | 429 | FreeUsageLimitError | 1.1 | 310 | 121f9071c8cfe8a034b5cb1fd248bf34 | http/1.1 | known-bad control |
| 11 | curl_cffi custom ja3=Bun's | POST chat | 429 | FreeUsageLimitError | ? | 192 | (attempted; JA3 string only, lossy) | ? | JA3-only override; not a full ClientHello match |
| 12 | curl h2 + SSLKEYLOGFILE | POST chat | 429 | FreeUsageLimitError | h2 | - | a05612f18e1a3af31c5048719da86fae | h2,http/1.1 | for decrypted h2 frame capture |

## ClientHellos (decoded fields, JA3 inputs)
- **Bun (PASS, #2/#9, stream 0 http/1.1):** ciphers(17)=[1301,1302,1303,c02b,c02f,c02c,c030,cca9,cca8,c009,c013,c00a,c014,009c,009d,002f,0035] exts(13)=[0(sni),23,65281,10(groups),11(ec_pt),35,16(alpn),5,13(sig_algs),18,51(key_share),45,43(supported_versions)] groups=[11ec,001d,0017,0018] alpn=[http/1.1] sig_algs(11)=[0403,0804,0401,0503,0805,0501,0806,0601,0807,0603,0201] ec_pt=[0]  JA3=98f7ade28fdbea56951611c3de429820
- **curl/OpenSSL (FAIL, #3/#4/#12):** ciphers(30)=[1302,1303,1301,c02c,c030,009f,cca9,cca8,ccaa,c02b,c02f,009e,c024,c028,006b,c023,c027,0067,c00a,c014,0039,c009,c013,0033,009d,009c,003d,003c,0035,002f] exts(13)=[65281,0,11,10,16,22,23,49,13,43,45,51,27] groups=[11ec,001d,0017,001e,0018,0019,0100,0101] alpn=[h2,http/1.1] (or [http/1.1]) sig_algs(26)=[0905,0906,0904,0403,0503,0603,0807,0808,081a,081b,081c,0809,080a,080b,0804,0805,0806,0401,0501,0601,0303,0301,0302,0402,0502,0602] ec_pt=[0,1,2]  JA3=a05612f18e1a3af31c5048719da86fae
- **httpx/OpenSSL (FAIL, #10):** ciphers same 30 as curl (different order) exts=[65281,0,11,10,35,16,22,23,13,43,45,51,27] (has 35 session_ticket vs curl 49 post_handshake_auth) alpn=[http/1.1] groups same 8  JA3=121f9071c8cfe8a034b5cb1fd248bf34
- **curl_cffi chrome (FAIL, #8):** GREASE present (2a2a cipher, 27242/51764/17613/65037/14906 ext types, 3a3a sigalg, baba group) 16 ciphers, 19 exts, alpn=[h2,http/1.1], sig_algs 12  JA3(no-GREASE)=3e7a0236ac8ddcee075fee180f928ba7

## h2 SETTINGS / pseudo-header order (curl, decrypted #12; Bun h2 not captured)
- curl client SETTINGS (stream 0): MAX_CONCURRENT_STREAMS=100, INITIAL_WINDOW_SIZE=65536, ENABLE_PUSH=0. WINDOW_UPDATE stream0 increment=1048510465.
- curl pseudo-header order: `:method, :scheme, :authority, :path` then headers: accept,authorization,content-type,user-agent,b3,traceparent,x-opencode-client,x-opencode-project,x-opencode-session,x-opencode-session-id,x-session-affinity,x-session-id,content-length.
- Bun: successful chat request used **HTTP/1.1** (ALPN=http/1.1, stream 0). Bun also opened an h2 conn (identical TLS to curl) but it was not the request-carrying stream. Bun h2 SETTINGS/headers not decrypted (Bun ignores SSLKEYLOGFILE).

## Conclusion (one sentence)
The gate is at the **TLS ClientHello fingerprint** layer (JA3), evidenced by row #4: curl --http1.1 with the same OpenSSL TLS fingerprint as curl h2 got 429 while Bun on the same HTTP/1.1 with a different BoringSSL TLS fingerprint (JA3 98f7ade28fdbea56951611c3de429820) got 200 on the same IP/headers/body; h2-vs-h1.1 made no difference.

## Requests spent (total 12 to opencode.ai)
#1 GET /models curl 200; #2 POST chat Bun 200; #3 POST chat curl-h2 429; #4 POST chat curl-h1.1 429; #5 GET /models httpx 200; #6 GET /models curl_cffi-chrome 200; #7 tls-client attempt (python failed to start, pcap captured opencode.ai SNI — uncertain, counted); #8 POST chat curl_cffi-chrome 429; #9 POST chat Bun 200; #10 POST chat httpx 429; #11 POST chat curl_cffi custom-ja3 429; #12 POST chat curl-h2+keylog 429. (7 chat / 4 catalog / 1 uncertain.)

## Not measured / limits
- Bun h2 SETTINGS/pseudo-header order: Bun ignored SSLKEYLOGFILE; successful request was http/1.1 anyway.
- Full JA4 / Akamai h2 fingerprint: not computed (no Bun h2 decrypt; JA3 computed manually from tshark fields).
- "Python + TLS profile that matched Bun's JA3 over h2" row: attempted (#11) via curl_cffi custom ja3 string (lossy; not a full ClientHello match) → 429. A true Bun-TLS match would require a BoringSSL-backed client or curl_cffi custom hello matching ext order+ALPN+sigalgs exactly.
- Whether OpenSSL with a Bun-identical ClientHello would pass: not proven (tooling limit), but TLS-layer conclusion is strongly supported by #2 vs #4.
- Pcaps kept on box: /tmp/bun.pcap /tmp/curl.pcap /tmp/curl_h1.pcap /tmp/httpx.pcap /tmp/cffi_chrome.pcap /tmp/cffi_chat.pcap /tmp/curl2.pcap /tmp/tlsclient.pcap and /tmp/curl_keys.log.