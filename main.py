#!/usr/bin/env python3
"""Lichess CLI — play chess from your terminal."""

import json
import os
import sys
import time
import threading
from pathlib import Path
from typing import Optional

import chess
import requests

CONFIG_DIR = Path.home() / ".config" / "chess-cli"
CONFIG_FILE = CONFIG_DIR / "config.json"
BASE_URL = "https://lichess.org"


# ── Config / auth ─────────────────────────────────────────────────────────────

def load_config() -> dict:
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE) as f:
            return json.load(f)
    return {}


def save_config(config: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_FILE, "w") as f:
        json.dump(config, f, indent=2)


def get_token() -> str:
    config = load_config()
    if "token" in config:
        return config["token"]

    print("\nNo API token found.")
    print("Create one at: https://lichess.org/account/oauth/token")
    print("Required scope: board:play\n")
    token = input("Paste your token: ").strip()
    if not token:
        print("No token provided. Exiting.")
        sys.exit(1)
    config["token"] = token
    save_config(config)
    return token


def clear_token() -> None:
    config = load_config()
    config.pop("token", None)
    save_config(config)
    print("Token cleared.")


def get_show_board() -> bool:
    return load_config().get("show_board", True)


def toggle_show_board() -> bool:
    config = load_config()
    new_val = not config.get("show_board", True)
    config["show_board"] = new_val
    save_config(config)
    return new_val


# ── Lichess API client ────────────────────────────────────────────────────────

class LichessClient:
    def __init__(self, token: str):
        self.token = token
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}"})

    def get_account(self) -> dict:
        r = self.session.get(f"{BASE_URL}/api/account", headers={"Accept": "application/json"})
        r.raise_for_status()
        return r.json()

    def get_ongoing_games(self) -> list:
        r = self.session.get(f"{BASE_URL}/api/account/playing", headers={"Accept": "application/json"})
        r.raise_for_status()
        return r.json().get("nowPlaying", [])

    def resign_game(self, game_id: str) -> dict:
        r = self.session.post(f"{BASE_URL}/api/board/game/{game_id}/resign")
        r.raise_for_status()
        return r.json()

    def make_move(self, game_id: str, uci_move: str) -> dict:
        r = self.session.post(f"{BASE_URL}/api/board/game/{game_id}/move/{uci_move}")
        r.raise_for_status()
        return r.json()

    def challenge_ai(self, level: int, color: str, clock_limit: int = None, clock_increment: int = None, days: int = None) -> dict:
        data: dict = {"level": level, "color": color}
        if days:
            data["days"] = days
        else:
            data["clock.limit"] = clock_limit
            data["clock.increment"] = clock_increment
        r = self.session.post(f"{BASE_URL}/api/challenge/ai", data=data)
        r.raise_for_status()
        return r.json()

    def challenge_user(self, username: str, rated: bool, color: str, clock_limit: int = None, clock_increment: int = None, days: int = None) -> dict:
        data: dict = {"rated": "true" if rated else "false", "color": color}
        if days:
            data["days"] = days
        else:
            data["clock.limit"] = clock_limit
            data["clock.increment"] = clock_increment
        r = self.session.post(f"{BASE_URL}/api/challenge/{username}", data=data)
        r.raise_for_status()
        return r.json()

    def cancel_challenge(self, challenge_id: str) -> None:
        self.session.post(f"{BASE_URL}/api/challenge/{challenge_id}/cancel")

    def stream_events(self):
        """Yield NDJSON events from the user event stream."""
        r = self.session.get(
            f"{BASE_URL}/api/stream/event",
            headers={"Accept": "application/x-ndjson"},
            stream=True,
            timeout=None,
        )
        r.raise_for_status()
        for raw in r.iter_lines():
            if raw:
                yield json.loads(raw)

    def stream_game(self, game_id: str):
        """Yield NDJSON events from the board game stream."""
        r = self.session.get(
            f"{BASE_URL}/api/board/game/stream/{game_id}",
            headers={"Accept": "application/x-ndjson"},
            stream=True,
            timeout=None,
        )
        r.raise_for_status()
        for raw in r.iter_lines():
            if raw:
                yield json.loads(raw)


# ── Board display helpers ─────────────────────────────────────────────────────

PIECE_SYMBOLS = {
    "P": "P", "N": "N", "B": "B", "R": "R", "Q": "Q", "K": "K",
    "p": "p", "n": "n", "b": "b", "r": "r", "q": "q", "k": "k",
}


def draw_board(board: chess.Board, my_color: chess.Color) -> str:
    lines = []
    if my_color == chess.WHITE:
        ranks = range(7, -1, -1)
        files = range(8)
        rank_labels = "87654321"
        file_label  = "  a b c d e f g h"
    else:
        ranks = range(8)
        files = range(7, -1, -1)
        rank_labels = "12345678"
        file_label  = "  h g f e d c b a"

    lines.append(file_label)
    for ri, rank in enumerate(ranks):
        row = f"{rank_labels[ri]} "
        for file in files:
            sq = chess.square(file, rank)
            piece = board.piece_at(sq)
            if piece is None:
                row += ". " if (rank + file) % 2 == 0 else "  "
            else:
                row += piece.symbol() + " "
        lines.append(row)
    lines.append(file_label)
    return "\n".join(lines)


def format_move_list(board: chess.Board) -> str:
    """Return the full move list in SAN, numbered."""
    tmp = chess.Board()
    parts = []
    for i, move in enumerate(board.move_stack):
        san = tmp.san(move)
        if i % 2 == 0:
            parts.append(f"{i // 2 + 1}. {san}")
        else:
            parts[-1] += f" {san}"
        tmp.push(move)
    return " ".join(parts) if parts else "(no moves yet)"


def parse_move(board: chess.Board, text: str) -> Optional[chess.Move]:
    """Accept UCI (e2e4, e7e8q) or SAN (e4, Nf3, O-O)."""
    text = text.strip()
    # UCI
    try:
        move = chess.Move.from_uci(text)
        if move in board.legal_moves:
            return move
    except ValueError:
        pass
    # SAN
    try:
        move = board.parse_san(text)
        if move in board.legal_moves:
            return move
    except Exception:
        pass
    return None


# ── Game playing loop ─────────────────────────────────────────────────────────

TERMINAL_STATUSES = {"mate", "resign", "draw", "stalemate", "timeout", "outoftime", "aborted", "noStart"}


def rebuild_board(moves_str: str) -> chess.Board:
    board = chess.Board()
    if moves_str:
        for uci in moves_str.split():
            try:
                board.push_uci(uci)
            except Exception:
                break
    return board


def render_game(board: chess.Board, my_color: chess.Color, game_id: str, opponent: str, status: str, show_board: bool = True) -> None:
    os.system("clear")
    my_side = "White" if my_color == chess.WHITE else "Black"
    print(f"── Game {game_id}  |  You: {my_side}  |  vs {opponent} ──\n")
    if show_board:
        print(draw_board(board, my_color))
        print()
    print(f"Moves: {format_move_list(board)}")
    if board.is_check():
        print("\n  *** CHECK ***")
    if status not in ("started", "created"):
        print(f"\n  Game over — {status}")


def play_game(client: LichessClient, game_info: dict, show_board: bool = True) -> None:
    game_id   = game_info["gameId"]
    my_color  = chess.WHITE if game_info.get("color", "white") == "white" else chess.BLACK
    opponent  = game_info.get("opponent", {}).get("username", "?")

    # Shared state updated by the stream thread
    state: dict = {}
    state_lock = threading.Lock()
    board_updated = threading.Event()
    stop_event = threading.Event()

    def stream_thread():
        try:
            for event in client.stream_game(game_id):
                if stop_event.is_set():
                    break
                etype = event.get("type")
                with state_lock:
                    if etype == "gameFull":
                        inner = event.get("state", {})
                        state.update(inner)
                        state["moves"]  = inner.get("moves", "")
                        state["status"] = inner.get("status", "started")
                    elif etype == "gameState":
                        state.update(event)
                        state["status"] = event.get("status", state.get("status", "started"))
                board_updated.set()
                if state.get("status") in TERMINAL_STATUSES:
                    break
        except Exception as e:
            with state_lock:
                state["stream_error"] = str(e)
            board_updated.set()

    t = threading.Thread(target=stream_thread, daemon=True)
    t.start()

    # Wait for the initial gameFull event
    print("Connecting to game stream…")
    board_updated.wait(timeout=10)
    board_updated.clear()

    with state_lock:
        if "stream_error" in state:
            print(f"Stream error: {state['stream_error']}")
            return

    import select

    COMMANDS = (
        "  /resign   — abandon la partie",
        "  /moves    — liste tous les coups légaux du tour actuel",
        "  /board    — affiche/cache l'échiquier",
        "  /quit     — quitte sans résigner",
        "  /help     — affiche cette aide",
    )

    def run_command(cmd: str) -> bool:
        """Execute a slash command. Returns True if the game loop should exit."""
        cmd = cmd.strip().lower()
        if cmd == "/quit":
            return True
        elif cmd == "/resign":
            confirm = input("Résigner cette partie ? (o/n) : ").strip().lower()
            if confirm == "o":
                try:
                    client.resign_game(game_id)
                    print("Partie résignée.")
                    time.sleep(1)
                except Exception as e:
                    print(f"Erreur : {e}")
                    time.sleep(1)
            return confirm == "o"
        elif cmd == "/moves":
            print("""
  ── Aide notation ─────────────────────────────────────────
  UCI  (case départ + case arrivée — toujours minuscules)
    e2e4        mouvement de pion
    g1f3        mouvement de cavalier
    e5d4        prise (le 'x' n'existe pas en UCI)
    e1g1        grand/petit roque (cases du roi)
    e7e8q       promotion (q/r/b/n en dernière lettre)

  SAN  (notation algébrique standard)
    e4          pion avance
    Nf3         cavalier en f3  (N B R Q K — majuscules)
    exd5        pion e prend en d5
    Nxf3        cavalier prend en f3
    O-O         petit roque
    O-O-O       grand roque
    e8=Q        promotion en dame
    exd8=Q      prise + promotion
    Nbd2        désambiguïsation (quel cavalier — colonne)
    N3d2        désambiguïsation (quel cavalier — rangée)
  ──────────────────────────────────────────────────────────
""")
            input("Entrée pour continuer…")
        elif cmd == "/board":
            nonlocal show_board
            show_board = not show_board
            print(f"Échiquier {'activé' if show_board else 'désactivé'}.")
            time.sleep(0.8)
        elif cmd == "/help":
            print("\nCommandes disponibles :")
            for line in COMMANDS:
                print(line)
            print()
            time.sleep(1.5)
        else:
            print(f"  Commande inconnue : {cmd}  (tapez /help)")
            time.sleep(1)
        return False

    print("Tapez un coup (e2e4 / Nf3) ou une commande (/help)\n")

    while True:
        with state_lock:
            moves_str = state.get("moves", "")
            status    = state.get("status", "started")
            err       = state.get("stream_error")

        board = rebuild_board(moves_str)
        render_game(board, my_color, game_id, opponent, status, show_board)

        if err:
            print(f"\nStream error: {err}")
            input("Appuyez sur Entrée pour quitter…")
            break

        if status in TERMINAL_STATUSES or board.is_game_over():
            result = board.result() if board.is_game_over() else status
            print(f"\nRésultat : {result}")
            input("Appuyez sur Entrée pour continuer…")
            break

        if board.turn == my_color:
            # ── Notre tour ────────────────────────────────────────────────────
            print()
            try:
                user_input = input("> ").strip()
            except (EOFError, KeyboardInterrupt):
                break

            if not user_input:
                continue
            elif user_input.startswith("/"):
                if run_command(user_input):
                    break
            else:
                move = parse_move(board, user_input)
                if move is None:
                    print(f"  Coup invalide : '{user_input}'. Réessayez.")
                    time.sleep(1.5)
                else:
                    try:
                        client.make_move(game_id, move.uci())
                        board_updated.wait(timeout=5)
                        board_updated.clear()
                    except requests.HTTPError as e:
                        body = e.response.text if e.response else str(e)
                        print(f"  Coup refusé : {body}")
                        time.sleep(2)
        else:
            # ── Tour de l'adversaire — attente du stream ───────────────────
            print("\nEn attente de l'adversaire… (tapez une commande + Entrée)")
            board_updated.wait(timeout=30)
            board_updated.clear()

            # Vérifier si l'utilisateur a tapé quelque chose pendant l'attente
            rlist, _, _ = select.select([sys.stdin], [], [], 0)
            if rlist:
                line = sys.stdin.readline().strip()
                if line.startswith("/"):
                    if run_command(line):
                        break

    stop_event.set()


# ── Menu helpers ──────────────────────────────────────────────────────────────

def list_and_select_game(client: LichessClient) -> None:
    print("\nFetching ongoing games…")
    try:
        games = client.get_ongoing_games()
    except Exception as e:
        print(f"Error: {e}")
        return

    if not games:
        print("No ongoing games.")
        return

    print(f"\n{'#':<4} {'Opponent':<20} {'Rating':<8} {'Color':<8} {'Speed':<12} {'Your turn?':<12} ID")
    print("─" * 80)
    for i, g in enumerate(games, 1):
        opp     = g.get("opponent", {})
        opp_name = opp.get("username", "?")
        opp_rat  = opp.get("rating", "?")
        color    = g.get("color", "?")
        speed    = g.get("speed", "?")
        my_turn  = "YES" if g.get("isMyTurn") else "no"
        gid      = g.get("gameId", "?")
        print(f"{i:<4} {opp_name:<20} {opp_rat:<8} {color:<8} {speed:<12} {my_turn:<12} {gid}")

    print("\n  0  Back")

    while True:
        try:
            choice = input("\nSelect game #: ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if choice == "0":
            return
        if choice.isdigit():
            idx = int(choice) - 1
            if 0 <= idx < len(games):
                game_action_menu(client, games[idx])
                return
        print("Invalid selection.")


def game_action_menu(client: LichessClient, game: dict) -> None:
    gid      = game.get("gameId")
    opponent = game.get("opponent", {}).get("username", "?")
    color    = game.get("color", "?")

    print(f"\nGame vs {opponent} — you play {color}  (ID: {gid})")
    print("  1  Play")
    print("  2  Resign")
    print("  0  Back")

    while True:
        try:
            choice = input("\nAction: ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if choice == "0":
            return
        elif choice == "1":
            play_game(client, game, show_board=get_show_board())
            return
        elif choice == "2":
            confirm = input(f"Resign game against {opponent}? (y/n): ").strip().lower()
            if confirm == "y":
                try:
                    client.resign_game(gid)
                    print("Game resigned.")
                except Exception as e:
                    print(f"Error: {e}")
            return
        print("Invalid choice.")


# ── New game helpers ──────────────────────────────────────────────────────────

# Each entry: (label, clock_limit_secs, increment_secs, days)
# days > 0 means correspondence; clock entries have days=0
TIME_CONTROLS = [
    ("1+0   Bullet",         60,   0, 0),
    ("2+1   Bullet",        120,   1, 0),
    ("3+0   Blitz",         180,   0, 0),
    ("3+2   Blitz",         180,   2, 0),
    ("5+0   Blitz",         300,   0, 0),
    ("10+0  Rapid",         600,   0, 0),
    ("10+5  Rapid",         600,   5, 0),
    ("15+10 Rapid",         900,  10, 0),
    ("1 day/move  Corresp.",   0,   0, 1),
    ("3 days/move Corresp.",   0,   0, 3),
    ("7 days/move Corresp.",   0,   0, 7),
    ("Custom clock",          -1,  -1, 0),
]


def ask_time_control() -> dict:
    """Return a dict with either clock keys or days key."""
    print("\nTime control:")
    for i, (label, _, _, _) in enumerate(TIME_CONTROLS, 1):
        print(f"  {i}  {label}")
    while True:
        try:
            c = input("\nChoice: ").strip()
        except (EOFError, KeyboardInterrupt):
            return {"clock_limit": 600, "clock_increment": 0}
        if c.isdigit():
            idx = int(c) - 1
            if 0 <= idx < len(TIME_CONTROLS):
                label, limit, inc, days = TIME_CONTROLS[idx]
                if days:
                    return {"days": days}
                if limit == -1:
                    try:
                        limit = int(input("Minutes per side: ")) * 60
                        inc   = int(input("Increment (seconds): "))
                    except ValueError:
                        print("Invalid. Using 10+0.")
                        return {"clock_limit": 600, "clock_increment": 0}
                return {"clock_limit": limit, "clock_increment": inc}
        print("Invalid choice.")


def ask_color() -> str:
    print("\nColor:  1 White  2 Black  3 Random")
    while True:
        try:
            c = input("Choice: ").strip()
        except (EOFError, KeyboardInterrupt):
            return "random"
        if c == "1": return "white"
        if c == "2": return "black"
        if c == "3": return "random"
        print("Invalid.")


def new_game_vs_ai(client: LichessClient) -> None:
    print("\nStockfish level (1-8):")
    while True:
        try:
            lvl = input("Level: ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if lvl.isdigit() and 1 <= int(lvl) <= 8:
            level = int(lvl)
            break
        print("Enter a number from 1 to 8.")

    tc = ask_time_control()
    color = ask_color()

    print("\nCreating game…")
    try:
        game = client.challenge_ai(level, color, **tc)
    except requests.HTTPError as e:
        print(f"Error: {e.response.text if e.response else e}")
        return

    resolved_color = game.get("color", "white" if color == "random" else color)
    game_info = {
        "gameId":   game["id"],
        "color":    resolved_color,
        "opponent": {"username": f"Stockfish level {level}"},
    }
    play_game(client, game_info, show_board=get_show_board())


def new_game_vs_player(client: LichessClient) -> None:
    try:
        username = input("\nOpponent username: ").strip()
    except (EOFError, KeyboardInterrupt):
        return
    if not username:
        return

    rated = input("Rated game? (y/n): ").strip().lower() == "y"
    tc = ask_time_control()
    color = ask_color()

    print(f"\nSending challenge to {username}…")
    try:
        resp = client.challenge_user(username, rated, color, **tc)
    except requests.HTTPError as e:
        print(f"Error: {e.response.text if e.response else e}")
        return

    challenge_id = (resp.get("challenge") or resp).get("id") or resp.get("id")
    print(f"Challenge sent (ID: {challenge_id}). Waiting for acceptance… (Ctrl+C to cancel)\n")

    try:
        for event in client.stream_events():
            etype = event.get("type")
            if etype == "gameStart":
                g = event.get("game", event)
                gid   = g.get("gameId") or g.get("id")
                col   = g.get("color", "white")
                opp   = g.get("opponent", {})
                opp_name = opp.get("username") if isinstance(opp, dict) else username
                print("Challenge accepted! Starting game…")
                game_info = {
                    "gameId":   gid,
                    "color":    col,
                    "opponent": {"username": opp_name or username},
                }
                play_game(client, game_info, show_board=get_show_board())
                return
            elif etype == "challengeDeclined":
                decl = event.get("challenge", {})
                if not challenge_id or decl.get("id") == challenge_id:
                    reason = decl.get("declineReason", "no reason given")
                    print(f"Challenge declined: {reason}")
                    return
    except KeyboardInterrupt:
        print("\nCancelled.")
        if challenge_id:
            client.cancel_challenge(challenge_id)


def new_game_menu(client: LichessClient) -> None:
    print("\n── New Game ──────────────────")
    print("  1  vs Computer (Stockfish)")
    print("  2  vs Player")
    print("  0  Back")
    try:
        choice = input("\nChoice: ").strip()
    except (EOFError, KeyboardInterrupt):
        return
    if choice == "1":
        new_game_vs_ai(client)
    elif choice == "2":
        new_game_vs_player(client)


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    print("=== Lichess CLI ===")

    token = get_token()
    client = LichessClient(token)

    try:
        account = client.get_account()
        username = account.get("username", "?")
        rating   = account.get("perfs", {}).get("rapid", {}).get("rating", "?")
        print(f"Logged in as {username} (rapid {rating})\n")
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 401:
            print("Invalid token. Clearing saved token.")
            clear_token()
        else:
            print(f"Authentication error: {e}")
        sys.exit(1)

    while True:
        board_status = "on" if get_show_board() else "off"
        print("\n── Main Menu ──────────────────")
        print("  1  List / play ongoing games")
        print("  2  New game")
        print(f"  3  Toggle board display (currently {board_status})")
        print("  4  Clear saved token")
        print("  0  Quit")
        try:
            choice = input("\nChoice: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nGoodbye!")
            break

        if choice == "0":
            print("Goodbye!")
            break
        elif choice == "1":
            list_and_select_game(client)
        elif choice == "2":
            new_game_menu(client)
        elif choice == "3":
            new_val = toggle_show_board()
            print(f"Board display {'enabled' if new_val else 'disabled'}.")
        elif choice == "4":
            clear_token()
            print("Run the app again to set a new token.")
            break
        else:
            print("Invalid choice.")


if __name__ == "__main__":
    main()
