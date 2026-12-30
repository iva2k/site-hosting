# Written by "site-hosting mail install". rspamd's controller (web interface and rspamc) on loopback only: with host
# networking, docker-mailserver's 0.0.0.0:11334 would be on the server's network.
bind_socket = "127.0.0.1:11334";
