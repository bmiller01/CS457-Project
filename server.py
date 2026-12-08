#!/usr/bin/env python3
"""Two-player Terminal Trivia TCP server for CS457."""

import argparse
import queue
import random
import socket
import threading
import time

HOST = "0.0.0.0"
TURN_SECONDS = 30

# Each question is (prompt, four options, correct option, explanation).
QUESTIONS = [
    ("Which transport protocol provides reliable, ordered delivery?",
     ["UDP", "TCP", "IP", "ARP"], "B",
     "TCP provides reliable, ordered byte-stream delivery."),
    ("Which OSI layer is responsible for logical addressing and routing?",
     ["Data Link", "Transport", "Network", "Application"], "C",
     "The Network layer handles logical addressing and routing."),
    ("What is the default port for DNS?",
     ["22", "53", "80", "443"], "B", "DNS conventionally uses port 53."),
    ("Which protocol dynamically assigns IP configuration to clients?",
     ["DHCP", "FTP", "SMTP", "SNMP"], "A",
     "DHCP assigns IP addresses and other network configuration."),
    ("Which TCP flag begins a typical connection handshake?",
     ["FIN", "RST", "ACK", "SYN"], "D",
     "A TCP connection normally begins with a SYN packet."),
    ("What does CIDR /24 represent in an IPv4 network?",
     ["24 host bits", "24 network bits", "24 subnets", "24 routers"], "B",
     "A /24 prefix contains 24 network bits."),
    ("Which device forwards frames using MAC address tables?",
     ["Router", "Switch", "Hub", "Repeater"], "B",
     "A Layer 2 switch forwards frames using MAC addresses."),
    ("What does ARP resolve on a local IPv4 network?",
     ["Name to IP", "IP to MAC", "Port to process", "MAC to DNS name"], "B",
     "ARP maps an IPv4 address to a MAC address."),
    ("Which DNS record maps a hostname to an IPv4 address?",
     ["AAAA", "MX", "A", "PTR"], "C",
     "An A record maps a hostname to an IPv4 address."),
    ("Which TCP value advertises the receiver's available buffer capacity?",
     ["Congestion window", "Receive window", "Routing metric", "TTL"], "B",
     "The advertised receive window supports TCP flow control."),
]

TIEBREAKERS = [
    ("Which IPv4 header field prevents packets circulating indefinitely?",
     ["Checksum", "TTL", "IHL", "DSCP"], "B",
     "Routers decrement TTL at each hop."),
    ("Which protocol secures web traffic using TLS?",
     ["HTTP", "HTTPS", "TFTP", "Telnet"], "B",
     "HTTPS is HTTP protected by TLS."),
]



class Player:
    """A player's stable identity and replaceable TCP connection."""

    def __init__(self, sock, address, name):
        self.name = name
        self.score = 0
        self.sock = sock
        self.address = address
        self.connected = True
        self.disconnected_at = None
        self.send_lock = threading.Lock()


class GameServer:
    def __init__(self, listener):
        self.listener = listener
        self.players = []
        self.players_lock = threading.RLock()
        self.state_lock = threading.RLock()
        self.incoming = queue.Queue()
        self.game_started = False
        self.game_over = False
        self.active_index = 0
        self.question_index = 0
        self.current_question = None
        self.current_number = 0
        self.current_total = len(QUESTIONS)
        self.turn_deadline = None
        self.accepting = True

    def send(self, player, *fields, sock=None):
        message = "|".join(str(v).replace("|", "/").replace("\n", " ")
                           for v in fields) + "\n"
        target = sock if sock is not None else player.sock
        try:
            with player.send_lock:
                target.sendall(message.encode("utf-8"))
            return True
        except OSError:
            self.mark_disconnected(player, target)
            return False

    def broadcast(self, *fields):
        with self.players_lock:
            players = list(self.players)
        for player in players:
            if player.connected:
                self.send(player, *fields)

    def mark_disconnected(self, player, sock):
        with self.players_lock:
            # Ignore a stale reader from a socket that has already been replaced.
            if player.sock is not sock or not player.connected:
                return
            player.connected = False
            player.disconnected_at = time.monotonic()
            try:
                sock.close()
            except OSError:
                pass
            print(f"[SERVER] {player.name} temporarily disconnected.")

    def reader(self, player, sock):
        buffer = b""
        try:
            sock.settimeout(None)
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if line:
                        fields = line.decode("utf-8", errors="replace").split("|")
                        self.incoming.put((player, sock, fields))
        except OSError:
            pass
        finally:
            self.mark_disconnected(player, sock)
            self.incoming.put((player, sock, ["DISCONNECT"]))

    def attach(self, player, sock, address):
        with self.state_lock, self.players_lock:
            old_sock = player.sock
            if player.disconnected_at is not None and self.turn_deadline is not None:
                # Pause the active turn clock for the entire outage, including
                # disconnects shorter than the game loop's polling interval.
                self.turn_deadline += time.monotonic() - player.disconnected_at
            player.sock = sock
            player.address = address
            player.connected = True
            player.disconnected_at = None
        if old_sock is not None and old_sock is not sock:
            try:
                old_sock.close()
            except OSError:
                pass
        threading.Thread(target=self.reader, args=(player, sock),
                         daemon=True).start()
        print(f"[SERVER] {player.name} connected/reconnected from {address}.")

    def read_join(self, conn):
        conn.settimeout(30)
        buffer = b""
        while b"\n" not in buffer:
            chunk = conn.recv(4096)
            if not chunk:
                raise ConnectionError("Client disconnected before joining.")
            buffer += chunk
            if len(buffer) > 8192:
                raise ValueError("JOIN message is too large.")
        fields = buffer.split(b"\n", 1)[0].decode(
            "utf-8", errors="replace").strip().split("|")
        if len(fields) < 2 or fields[0] != "JOIN":
            raise ValueError("Expected JOIN|player_name|timestamp.")
        return fields[1][:20] or "Player"

    def accept_connections(self):
        while self.accepting:
            try:
                conn, address = self.listener.accept()
                name = self.read_join(conn)
                with self.players_lock:
                    player = next((p for p in self.players
                                   if p.name.casefold() == name.casefold()), None)
                    if player is not None and player.connected:
                        self.send(player, "ERROR", "Player is already connected",
                                  int(time.time()), sock=conn)
                        conn.close()
                        continue
                    if player is None:
                        if self.game_started or len(self.players) >= 2:
                            conn.sendall(b"ERROR|No matching disconnected player slot|0\n")
                            conn.close()
                            continue
                        player = Player(conn, address, name)
                        self.players.append(player)
                        player.sock = None
                        player.connected = False
                self.attach(player, conn, address)
                if not self.game_started:
                    with self.players_lock:
                        if len(self.players) == 2 and all(p.connected for p in self.players):
                            self.game_started = True
                            self.broadcast("GAME_START", self.players[0].name,
                                           self.players[1].name, int(time.time()))
                            print("[SERVER] Both players connected. Game started.")
                        else:
                            self.send(player, "LOBBY_WAIT", player.name,
                                      int(time.time()))
                else:
                    self.resume_state()
            except socket.timeout:
                continue
            except (OSError, ValueError, ConnectionError) as error:
                if self.accepting:
                    print(f"[SERVER] Rejected connection: {error}")
                try:
                    conn.close()
                except (OSError, UnboundLocalError):
                    pass

    def scores_message(self):
        p1, p2 = self.players
        active = self.players[self.active_index]
        return ("STATE_UPDATE", p1.name, p1.score, p2.name, p2.score,
                active.name, int(time.time()))

    def resume_state(self):
        with self.state_lock, self.players_lock:
            if len(self.players) != 2 or not self.game_started:
                return
            p1, p2 = self.players
            active = self.players[self.active_index]
            q = self.current_question
            if q is None:
                self.broadcast(*self.scores_message())
                return
            remaining = max(0, int(self.turn_deadline - time.monotonic()))
            fields = ("STATE_RESUME", p1.name, p1.score, p2.name, p2.score,
                      active.name, self.current_number, self.current_total,
                      q[0], *q[1], remaining)
            self.broadcast(*fields)
            print("[SERVER] Current game state sent to both players.")

    def wait_for_reconnections(self):
        """Pause game progression while either player is disconnected."""
        while True:
            with self.players_lock:
                disconnected = [p for p in self.players if not p.connected]
                if not disconnected:
                    self._waiting_notice = False
                    return True
                now = time.monotonic()
                expired = [p for p in disconnected
                           if p.disconnected_at is not None
                           and now - p.disconnected_at >= 60]
                if expired:
                    for p in expired:
                        print(f"[SERVER] Grace period expired for {p.name}.")
                    return False
            if not getattr(self, "_waiting_notice", False):
                print("[SERVER] Waiting up to 60 seconds for reconnection...")
                self._waiting_notice = True
            if not disconnected:
                self._waiting_notice = False
            time.sleep(0.1)

    def play_turn(self, question, number, total):
        self.current_question = question
        self.current_number = number
        self.current_total = total
        if not self.wait_for_reconnections():
            return None
        active = self.players[self.active_index]
        waiting = self.players[1 - self.active_index]
        self.turn_deadline = time.monotonic() + TURN_SECONDS
        self.send(active, "QUESTION", number, total, question[0],
                  *question[1], int(self.turn_deadline))
        self.send(waiting, "WAIT_TURN", active.name, int(time.time()))

        while True:
            if not self.wait_for_reconnections():
                return None
            remaining = self.turn_deadline - time.monotonic()
            if remaining <= 0:
                self.send(active, "TIMEOUT", active.name, int(time.time()))
                self.broadcast("FEEDBACK",
                               f"{active.name} ran out of time. No point awarded.")
                self.active_index = 1 - self.active_index
                self.broadcast(*self.scores_message())
                self.current_question = None
                return False
            try:
                sender, source_sock, fields = self.incoming.get(timeout=min(remaining, 0.2))
            except queue.Empty:
                continue
            if fields[0] in ("DISCONNECT", "QUIT"):
                continue
            # Ignore data queued by an obsolete connection.
            if sender.sock is not source_sock or not sender.connected:
                continue
            if sender is not active:
                self.send(sender, "ERROR", "It is not your turn", int(time.time()))
                continue
            if fields[0] != "ANSWER" or len(fields) < 2:
                self.send(sender, "ERROR", "Expected ANSWER|A/B/C/D|timestamp",
                          int(time.time()))
                continue
            answer = fields[1].strip().upper()
            if answer not in ("A", "B", "C", "D"):
                self.send(sender, "ERROR", "Answer must be A, B, C, or D",
                          int(time.time()))
                continue
            correct = answer == question[2]
            if correct:
                active.score += 1
                self.broadcast("FEEDBACK",
                               f"{active.name} answered correctly! +1 point.")
            else:
                self.broadcast("FEEDBACK",
                               f"{active.name} answered incorrectly. "
                               f"Correct answer: {question[2]}. {question[3]}")
            self.active_index = 1 - self.active_index
            self.broadcast(*self.scores_message())
            self.current_question = None
            return correct

    def run_game(self):
        while self.question_index < len(QUESTIONS):
            question = QUESTIONS[self.question_index]
            self.question_index += 1
            result = self.play_turn(
                question, self.question_index, len(QUESTIONS))
            if result is None:
                self.finish_after_disconnect()
                return
        if self.players[0].score == self.players[1].score:
            self.broadcast("FEEDBACK",
                           "The score is tied! Starting sudden-death tiebreaker.")
            while True:
                question = random.choice(TIEBREAKERS)
                result = self.play_turn(question, "TB", "TB")
                if result is None:
                    self.finish_after_disconnect()
                    return
                if result:
                    winner = self.players[1 - self.active_index]
                    break
        else:
            winner = max(self.players, key=lambda p: p.score)
        self.broadcast("GAME_OVER", self.players[0].name, self.players[0].score,
                       self.players[1].name, self.players[1].score,
                       winner.name, int(time.time()))
        self.game_over = True

    def finish_after_disconnect(self):
        self.game_over = True
        self.broadcast("GAME_OVER", self.players[0].name, self.players[0].score,
                       self.players[1].name, self.players[1].score,
                       "NONE", int(time.time()))
        print("[SERVER] Game ended because the 60-second grace period expired.")

    def close(self):
        self.accepting = False
        try:
            self.listener.close()
        except OSError:
            pass
        for player in self.players:
            try:
                player.sock.shutdown(socket.SHUT_RDWR)
            except (OSError, AttributeError):
                pass
            try:
                player.sock.close()
            except (OSError, AttributeError):
                pass


def main():
    parser = argparse.ArgumentParser(
        description="Two-player Terminal Trivia server with reconnection support")
    parser.add_argument("-p", "--port", type=int, required=True,
                        help="TCP port on which the server listens")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("port must be between 1024 and 65535")

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((HOST, args.port))
    listener.listen(5)
    listener.settimeout(1)
    print(f"[SERVER] Listening on {HOST}:{args.port}")

    game = GameServer(listener)
    accept_thread = threading.Thread(target=game.accept_connections, daemon=True)
    accept_thread.start()
    try:
        while not game.game_started:
            time.sleep(0.1)
        game.run_game()
        print("[SERVER] Game finished.")
    except KeyboardInterrupt:
        print("\n[SERVER] Shutting down.")
    finally:
        game.close()


if __name__ == "__main__":
    main()
