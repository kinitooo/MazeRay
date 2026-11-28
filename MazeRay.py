import json
import zipfile
import io
import math
from pathlib import Path
import pygame
from pygame.locals import *

CEILING_COLOR = (135, 206, 235)
FLOOR_COLOR = (70, 70, 80)
EMPTY_TILE = '0'

# Luz: um bloco com "luminosidade" > 1 no map_config escurece mais tarde com a distância
# e vaza luz para os blocos vizinhos.
LIGHT_BLEED = 0.5   # que fração do "excesso de luz" chega nos vizinhos (0 = não vaza, 1 = igual à fonte)
LIGHT_RADIUS = 1    # até quantos blocos de distância a luz vaza (cada bloco a mais multiplica por LIGHT_BLEED de novo)

# Opções da tela de Configurações. As chaves são as mesmas do config.json.
MOUSE_SENS_MIN = 0.0005
MOUSE_SENS_MAX = 0.0100
MOUSE_SENS_STEP = 0.0005
SETTINGS_ITEMS = [
    {"key": "mirror_floor", "label": "Chão espelhado", "kind": "bool"},
    {"key": "mouse_sensitivity", "label": "Sensibilidade do mouse", "kind": "range"},
    {"key": "arrows_turn", "label": "Setas giram a câmara", "kind": "bool"},
    {"key": "render_scale", "label": "Qualidade gráfica", "kind": "choice",
     "choices": [1, 2, 3], "names": {1: "Alta (nítido)", 2: "Média", 3: "Baixa (pixelado)"}},
]


class Engine:
    def __init__(self):
        pygame.init()
        pygame.font.init()
        self.font = pygame.font.SysFont("Arial", 36)
        self.font_small = pygame.font.SysFont("Arial", 24)

        # 1. Configurações globais
        self.config = self.load_config()
        self.screen_width = self.config.get("window_width", 800)
        self.screen_height = self.config.get("window_height", 600)

        self.screen = pygame.display.set_mode((self.screen_width, self.screen_height))
        pygame.display.set_caption("MazeRay")
        self.clock = pygame.time.Clock()

        # Ajustes que o jogador muda na tela de Configurações (ficam salvos no config.json)
        self.settings = self.load_settings()
        self.settings_dirty = False
        self.in_settings = False
        self.settings_cursor = 0

        # Resolução interna: o mundo 3D é desenhado numa superfície menor e
        # esticado para a janela (muito mais rápido). Controlado por settings["render_scale"].
        self.floor_cache = {}
        self.apply_render_scale()

        # Constantes do jogador / câmara
        self.player_speed = 3.0
        self.player_rot_speed = 2.5       # usado nas setas, se "Setas giram a câmara" estiver ligado
        self.fov = math.pi / 3
        self.max_depth = 16.0             # distância em que o escurecimento chega ao máximo
        self.anim_speed = 0.1             # segundos por frame de animação

        self.show_fps = False

        # Diretórios e lista de mapas
        self.games_dir = Path(self.config.get("games_directory", "./games"))
        self.available_games = self.scan_available_games()
        self.selected_game_idx = 0
        start_game = self.config.get("start_game")
        if start_game in self.available_games:
            self.selected_game_idx = self.available_games.index(start_game)

        # Estado do menu
        self.game_loaded = False
        self.menu_message = ""
        self.reset_game_state()
        self.enter_menu()

    # ------------------------------------------------------------------
    # ESTADO / CONFIG
    # ------------------------------------------------------------------
    def load_config(self):
        config_path = Path("config.json")
        if config_path.exists():
            with open(config_path, "r", encoding="utf-8") as f:
                return json.load(f)
        default_config = {
            "window_width": 800,
            "window_height": 600,
            "clock": 60,
            "render_scale": 2,
            "mirror_floor": True,
            "mouse_sensitivity": 0.003,
            "arrows_turn": False,
            "games_directory": "./games",
            "start_game": ""
        }
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(default_config, f, indent=4)
        return default_config

    # ------------------------------------------------------------------
    # CONFIGURAÇÕES (tela do menu + salvar no config.json)
    # ------------------------------------------------------------------
    def load_settings(self):
        """Lê os ajustes do config.json, com valor padrão e proteção contra valor inválido."""
        cfg = self.config

        def as_float(value, default):
            try:
                return float(value)
            except (TypeError, ValueError):
                return default

        scale = int(as_float(cfg.get("render_scale", 2), 2))
        scale = min((1, 2, 3), key=lambda c: abs(c - scale))  # só existem 1, 2 e 3
        sens = as_float(cfg.get("mouse_sensitivity", 0.003), 0.003)
        sens = min(MOUSE_SENS_MAX, max(MOUSE_SENS_MIN, sens))
        return {
            "mirror_floor": bool(cfg.get("mirror_floor", True)),
            "mouse_sensitivity": sens,
            "arrows_turn": bool(cfg.get("arrows_turn", False)),
            "render_scale": scale,
        }

    def save_config(self):
        self.config.update(self.settings)
        try:
            with open("config.json", "w", encoding="utf-8") as f:
                json.dump(self.config, f, indent=4)
            self.settings_dirty = False
        except OSError as e:
            print(f"[Aviso] Não consegui salvar o config.json: {e}")

    def apply_render_scale(self):
        """(Re)cria a superfície interna no tamanho certo para a qualidade escolhida."""
        self.render_scale = self.settings["render_scale"]
        self.render_width = max(1, self.screen_width // self.render_scale)
        self.render_height = max(1, self.screen_height // self.render_scale)
        self.render_surface = pygame.Surface((self.render_width, self.render_height)).convert()
        self.z_buffer = [float('inf')] * self.render_width
        self.floor_cache = {}

    def format_setting(self, item):
        value = self.settings[item["key"]]
        if item["kind"] == "bool":
            return "Ligado" if value else "Desligado"
        if item["kind"] == "range":
            return f"{value * 1000:.1f}"
        return item["names"].get(value, str(value))

    def change_setting(self, item, direction):
        key = item["key"]
        value = self.settings[key]
        if item["kind"] == "bool":
            self.settings[key] = not value
        elif item["kind"] == "range":
            new_value = round(value + direction * MOUSE_SENS_STEP, 5)
            self.settings[key] = min(MOUSE_SENS_MAX, max(MOUSE_SENS_MIN, new_value))
        else:  # choice: dá a volta nas opções
            choices = item["choices"]
            self.settings[key] = choices[(choices.index(value) + direction) % len(choices)]
            if key == "render_scale":
                self.apply_render_scale()
        self.settings_dirty = True

    def close_settings(self):
        self.in_settings = False
        if self.settings_dirty:
            self.save_config()

    def handle_settings_keydown(self, key):
        last = len(SETTINGS_ITEMS)  # a última linha é o "Voltar"
        if key in (K_UP, K_w):
            self.settings_cursor = (self.settings_cursor - 1) % (last + 1)
        elif key in (K_DOWN, K_s):
            self.settings_cursor = (self.settings_cursor + 1) % (last + 1)
        elif key == K_ESCAPE:
            self.close_settings()
        elif self.settings_cursor == last:
            if key == K_RETURN:
                self.close_settings()
        else:
            item = SETTINGS_ITEMS[self.settings_cursor]
            if key in (K_LEFT, K_a):
                self.change_setting(item, -1)
            elif key in (K_RIGHT, K_d):
                self.change_setting(item, +1)
            elif key == K_RETURN and item["kind"] != "range":
                self.change_setting(item, +1)

    def draw_settings(self):
        cx = self.screen_width // 2
        title = self.font_small.render("-- CONFIGURAÇÕES --", True, (0, 255, 255))
        self.screen.blit(title, title.get_rect(center=(cx, 190)))

        rows = [f"{item['label']}:  < {self.format_setting(item)} >" for item in SETTINGS_ITEMS]
        rows.append("Voltar")
        for i, text in enumerate(rows):
            color = (255, 255, 0) if i == self.settings_cursor else (150, 150, 150)
            surf = self.font_small.render(text, True, color)
            self.screen.blit(surf, surf.get_rect(center=(cx, 250 + i * 45)))

        hint = self.font_small.render("UP/DOWN escolhe, ESQUERDA/DIREITA muda, ENTER alterna, ESC volta", True, (100, 100, 100))
        self.screen.blit(hint, hint.get_rect(center=(cx, self.screen_height - 60)))

    def reset_game_state(self):
        """Zera tudo que pertence a uma partida (chamado antes de carregar um mapa)."""
        self.map_grid = []
        self.map_config = {}
        self.textures = {}
        self.items = []
        self.entities = []
        self.animations = {}
        self.item_rules = {}
        self.light_grid = []
        self.floor_cache = {}
        self.z_buffer = [float('inf')] * self.render_width

        self.inventory = [None] * 5
        self.inventory_visible = True
        self.selected_slot = 0

        self.player_x = 2.0
        self.player_y = 2.0
        self.player_angle = 0.0

        self.active_animation = None
        self.anim_frame_index = 0
        self.anim_timer = 0.0

        self.last_collected_text = ""
        self.collected_text_timer = 0.0

    def enter_menu(self):
        self.state = "MENU"
        self.in_map_selector = False
        self.in_settings = False
        self.selected_option = 0
        pygame.event.set_grab(False)
        pygame.mouse.set_visible(True)

    def enter_game(self):
        self.state = "GAME"
        pygame.mouse.set_visible(False)
        pygame.event.set_grab(True)
        pygame.mouse.get_rel()  # descarta o movimento acumulado, senão a câmara dá um tranco

    # ------------------------------------------------------------------
    # CARREGAMENTO DE MAPA
    # ------------------------------------------------------------------
    def scan_available_games(self):
        games = []
        if self.games_dir.exists():
            for item in self.games_dir.iterdir():
                if item.is_dir() and (item / "map.txt").exists():
                    games.append(item.name)
        return sorted(games)

    def load_game_data(self, game_name):
        """Carrega um mapa. Devolve True se deu certo."""
        game_path = self.games_dir / game_name
        print(f"[Engine] A carregar jogo de: {game_path.resolve()}")

        if not game_path.exists():
            print(f"[Erro] A pasta do jogo '{game_name}' não existe!")
            return False

        self.reset_game_state()

        # map_config.json
        config_map_path = game_path / "map_config.json"
        if config_map_path.exists():
            try:
                with open(config_map_path, "r", encoding="utf-8") as f:
                    self.map_config = json.load(f)
            except json.JSONDecodeError as e:
                print(f"[Erro] map_config.json inválido: {e}")

        # map.txt (e procura o 'P' de spawn)
        map_txt_path = game_path / "map.txt"
        if map_txt_path.exists():
            with open(map_txt_path, "r", encoding="utf-8") as f:
                self.map_grid = [line.rstrip('\r\n') for line in f if line.strip()]

            for row_idx, row in enumerate(self.map_grid):
                if 'P' in row:
                    col_idx = row.index('P')
                    self.player_x = col_idx + 0.5
                    self.player_y = row_idx + 0.5
                    self.map_grid[row_idx] = row[:col_idx] + EMPTY_TILE + row[col_idx + 1:]
                    print(f"[Engine] Spawn do player em: X={self.player_x:.2f}, Y={self.player_y:.2f}")
                    break

        if not self.map_grid:
            print(f"[Erro] '{game_name}' não tem um map.txt válido!")
            return False

        self.build_light_grid()
        self.load_textures(game_path)
        self.load_items(game_path)
        self.load_item_definitions(game_path)
        self.load_entities(game_path)
        self.load_animations(game_path)
        return True

    @staticmethod
    def _is_image(filename):
        name = Path(filename).name
        return filename.lower().endswith(('.png', '.jpg', '.jpeg')) and not name.startswith("._")

    def load_textures(self, game_path):
        zip_path = game_path / "textures.zip"
        if not zip_path.exists():
            print(f"[Aviso] textures.zip não encontrado em {zip_path}")
            return
        with zipfile.ZipFile(zip_path, 'r') as z:
            for filename in z.namelist():
                if not self._is_image(filename):
                    continue
                try:
                    with z.open(filename) as img_file:
                        image = pygame.image.load(io.BytesIO(img_file.read())).convert_alpha()
                except pygame.error as e:
                    print(f"[Aviso] Não consegui ler a textura {filename}: {e}")
                    continue
                key = Path(filename).name
                self.textures[key] = image
                print(f"[Engine] Textura carregada: {key} ({image.get_width()}x{image.get_height()})")

    def load_items(self, game_path):
        """Lê items.txt: x, y, textura, nome"""
        items_file = game_path / "items.txt"
        if not items_file.exists():
            print(f"[Engine] Nenhum ficheiro items.txt encontrado em {items_file}")
            return
        with open(items_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 4:
                    try:
                        x, y = float(parts[0]), float(parts[1])
                    except ValueError:
                        print(f"[Engine] Erro ao converter coordenadas no items.txt: {line}")
                        continue
                    self.items.append({
                        "x": x, "y": y,
                        "texture": parts[2], "nome": parts[3],
                        "collected": False
                    })
                    print(f"[Engine] Item carregado: {parts[3]} em ({x}, {y})")

    def load_entities(self, game_path):
        """Lê entities.txt: x, y, textura, nome (objetos sólidos)"""
        entities_file = game_path / "entities.txt"
        if not entities_file.exists():
            print("[Engine] Nenhum ficheiro entities.txt encontrado.")
            return
        with open(entities_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 4:
                    try:
                        x, y = float(parts[0]), float(parts[1])
                    except ValueError:
                        print(f"[Engine] Erro ao converter coordenadas no entities.txt: {line}")
                        continue
                    self.entities.append({"x": x, "y": y, "texture": parts[2], "nome": parts[3]})
                    print(f"[Engine] Entidade sólida carregada: {parts[3]} em ({x}, {y})")

    @staticmethod
    def _is_number(text):
        try:
            float(text)
            return True
        except ValueError:
            return False

    def load_item_definitions(self, game_path):
        """Lê item_definitions.txt: nome, tecla, tipo, alvo (x,y ou id), [animacao]"""
        rules_file = game_path / "item_definitions.txt"
        if not rules_file.exists():
            return
        with open(rules_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue

                parts = [p.strip() for p in line.split(",") if p.strip()]
                if len(parts) < 4:
                    continue

                item_name, tecla, alvo_tipo = parts[0], parts[1].lower(), parts[2]
                rest = parts[3:]

                # O alvo pode ser "x,y" (dois números seguidos) ou um único id
                if len(rest) >= 2 and self._is_number(rest[0]) and self._is_number(rest[1]):
                    alvo_id = f"{rest[0]},{rest[1]}"
                    animacao = rest[2] if len(rest) > 2 else ""
                else:
                    alvo_id = rest[0]
                    animacao = rest[1] if len(rest) > 1 else ""

                if item_name not in self.item_rules:
                    try:
                        pygame.key.key_code(tecla)
                    except ValueError:
                        print(f"[Aviso] Tecla inválida '{tecla}' para o item '{item_name}'")
                    self.item_rules[item_name] = {
                        "tecla": tecla,
                        "alvo_tipo": alvo_tipo,
                        "alvos": [],
                        "animacao": animacao
                    }
                self.item_rules[item_name]["alvos"].append(alvo_id)

        print(f"[Engine] {len(self.item_rules)} definições de itens carregadas!")

    def load_animations(self, game_path):
        """Lê animations.zip: cada pasta dentro do zip é uma animação (frames em ordem alfabética)."""
        anim_zip = game_path / "animations.zip"
        if not anim_zip.exists():
            print(f"[Engine] Nenhum ficheiro animations.zip encontrado em {anim_zip}")
            return

        with zipfile.ZipFile(anim_zip, 'r') as z:
            anim_files = {}
            for filename in z.namelist():
                if not self._is_image(filename):
                    continue
                parts = filename.split('/')
                if len(parts) > 1:
                    anim_files.setdefault(parts[-2].lower(), []).append(filename)

            for anim_name, files in anim_files.items():
                frames = []
                for fname in sorted(files):
                    try:
                        with z.open(fname) as img_file:
                            frames.append(pygame.image.load(io.BytesIO(img_file.read())).convert_alpha())
                    except pygame.error as e:
                        print(f"[Aviso] Frame inválido {fname}: {e}")
                if frames:
                    self.animations[anim_name] = frames
                    print(f"[Engine] Animação carregada: '{anim_name}' com {len(frames)} frames.")

    # ------------------------------------------------------------------
    # MAPA / COLISÃO
    # ------------------------------------------------------------------
    def tile_at(self, map_x, map_y):
        """Devolve o caractere do bloco, ou None se estiver fora do mapa."""
        if 0 <= map_y < len(self.map_grid):
            row = self.map_grid[map_y]
            if 0 <= map_x < len(row):
                return row[map_x]
        return None

    def is_walkable(self, x, y):
        return self.tile_at(int(x), int(y)) == EMPTY_TILE

    def hits_entity(self, x, y, radius=0.35):
        """Bloqueia só se a nova posição chega MAIS PERTO da entidade (assim dá pra sair se já estiver encostado)."""
        for ent in self.entities:
            d_new = math.hypot(x - ent["x"], y - ent["y"])
            if d_new < radius:
                d_old = math.hypot(self.player_x - ent["x"], self.player_y - ent["y"])
                if d_new < d_old:
                    return True
        return False

    def try_move(self, dx, dy):
        """Move o jogador testando X e Y separados, para deslizar nas paredes."""
        margin = 0.2  # "gordura" do jogador, evita a câmara entrar na parede

        if dx != 0:
            new_x = self.player_x + dx
            probe_x = new_x + math.copysign(margin, dx)
            if (self.is_walkable(probe_x, self.player_y - margin)
                    and self.is_walkable(probe_x, self.player_y + margin)
                    and not self.hits_entity(new_x, self.player_y)):
                self.player_x = new_x

        if dy != 0:
            new_y = self.player_y + dy
            probe_y = new_y + math.copysign(margin, dy)
            if (self.is_walkable(self.player_x - margin, probe_y)
                    and self.is_walkable(self.player_x + margin, probe_y)
                    and not self.hits_entity(self.player_x, new_y)):
                self.player_y = new_y

    # ------------------------------------------------------------------
    # INPUT
    # ------------------------------------------------------------------
    def handle_input(self, dt):
        """Input contínuo (segurar tecla). Teclas de um toque só ficam em handle_game_keydown."""
        keys = pygame.key.get_pressed()

        # Mouse look (e as setas, se estiver ligado nas Configurações)
        mouse_rel_x, _ = pygame.mouse.get_rel()
        self.player_angle += mouse_rel_x * self.settings["mouse_sensitivity"]
        arrows_turn = self.settings["arrows_turn"]
        if arrows_turn:
            if keys[K_LEFT]:
                self.player_angle -= self.player_rot_speed * dt
            if keys[K_RIGHT]:
                self.player_angle += self.player_rot_speed * dt

        cos_a = math.cos(self.player_angle)
        sin_a = math.sin(self.player_angle)
        dx = dy = 0.0

        if keys[K_w] or keys[K_UP]:
            dx += cos_a
            dy += sin_a
        if keys[K_s] or keys[K_DOWN]:
            dx -= cos_a
            dy -= sin_a
        # Strafe: A/D (e as setas, quando elas não estão girando a câmara)
        if keys[K_d] or (not arrows_turn and keys[K_RIGHT]):  # direita
            dx -= sin_a
            dy += cos_a
        if keys[K_a] or (not arrows_turn and keys[K_LEFT]):  # esquerda
            dx += sin_a
            dy -= cos_a

        # Normaliza para andar na diagonal não ser mais rápido
        length = math.hypot(dx, dy)
        if length > 0:
            step = self.player_speed * dt
            self.try_move(dx / length * step, dy / length * step)

        self.check_item_pickup()

    def handle_game_keydown(self, key):
        if key == K_ESCAPE:
            self.enter_menu()
            return
        if key == K_F3:
            self.show_fps = not self.show_fps
            return

        # Seleção de slot (1 a 5)
        if K_1 <= key <= K_5:
            self.selected_slot = key - K_1
            return

        # Tecla de ativação do item selecionado
        active_item = self.inventory[self.selected_slot]
        if active_item is not None:
            tecla = active_item.get("tecla", "")
            if tecla:
                try:
                    if key == pygame.key.key_code(tecla):
                        self.activate_item(active_item)
                        return
                except ValueError:
                    pass  # tecla inválida (já avisamos ao carregar as definições)

        if key == K_r:
            self.drop_selected_item()

    def handle_menu_keydown(self, key):
        """Devolve False se o jogador pediu para sair do programa."""
        if self.in_settings:
            self.handle_settings_keydown(key)
            return True

        if self.in_map_selector:
            if self.available_games:
                if key in (K_UP, K_w):
                    self.selected_game_idx = (self.selected_game_idx - 1) % len(self.available_games)
                elif key in (K_DOWN, K_s):
                    self.selected_game_idx = (self.selected_game_idx + 1) % len(self.available_games)
            if key in (K_RETURN, K_ESCAPE) or not self.available_games:
                self.in_map_selector = False
            return True

        items = self.get_menu_items()
        if key in (K_UP, K_w):
            self.selected_option = (self.selected_option - 1) % len(items)
        elif key in (K_DOWN, K_s):
            self.selected_option = (self.selected_option + 1) % len(items)
        elif key == K_ESCAPE and self.game_loaded:
            self.enter_game()
        elif key == K_RETURN:
            action = items[self.selected_option][1]
            if action == "continue":
                self.enter_game()
            elif action == "play":
                if not self.available_games:
                    self.menu_message = f"Nenhum mapa encontrado em {self.games_dir}"
                else:
                    name = self.available_games[self.selected_game_idx]
                    self.game_loaded = False
                    if self.load_game_data(name):
                        self.game_loaded = True
                        self.menu_message = ""
                        self.enter_game()
                    else:
                        self.menu_message = f"Não foi possível carregar '{name}'"
            elif action == "map":
                self.in_map_selector = True
            elif action == "settings":
                self.in_settings = True
                self.settings_cursor = 0
            elif action == "quit":
                return False
        return True

    def get_menu_items(self):
        items = []
        if self.game_loaded:
            items.append(("Continuar", "continue"))
        items.append(("Novo jogo" if self.game_loaded else "Jogar", "play"))
        items.append(("Escolher Mapa", "map"))
        items.append(("Configurações", "settings"))
        items.append(("Sair", "quit"))
        return items

    # ------------------------------------------------------------------
    # ITENS
    # ------------------------------------------------------------------
    def check_item_pickup(self):
        for item in self.items:
            if item.get("collected", False):
                continue
            if math.hypot(self.player_x - item["x"], self.player_y - item["y"]) < 0.4:
                if self.add_to_inventory(item):
                    item["collected"] = True
                elif self.collected_text_timer <= 0:
                    self.last_collected_text = "Inventário cheio!"
                    self.collected_text_timer = 2.0
        self.items = [i for i in self.items if not i.get("collected", False)]

    def add_to_inventory(self, item_data):
        for i in range(len(self.inventory)):
            if self.inventory[i] is None:
                item_name = item_data.get("nome", "")
                rule = self.item_rules.get(item_name)
                if rule:
                    rule = dict(rule)
                    rule["alvos"] = list(rule["alvos"])
                    item_data.update(rule)

                self.inventory[i] = item_data
                self.last_collected_text = f"coletado: {item_name}"
                self.collected_text_timer = 3.0
                print(f"[Engine] Item '{item_name}' adicionado ao Slot {i+1}")
                return True
        return False

    def drop_selected_item(self):
        """Larga o item do slot atual no mundo, à frente do jogador."""
        active_item = self.inventory[self.selected_slot]
        if active_item is None:
            return

        # Tenta largar à frente; se tiver parede perto, tenta mais perto
        for dist in (0.8, 0.6, 0.45):
            drop_x = self.player_x + math.cos(self.player_angle) * dist
            drop_y = self.player_y + math.sin(self.player_angle) * dist
            if self.is_walkable(drop_x, drop_y):
                break
        else:
            self.last_collected_text = "Sem espaço para largar aqui!"
            self.collected_text_timer = 2.0
            return

        item_name = active_item.get("nome", "Item")
        dropped_item = {
            "x": drop_x, "y": drop_y,
            "texture": active_item.get("texture"),
            "nome": item_name,
            "collected": False
        }
        for key in ["tecla", "alvo_tipo", "alvo_id", "alvos", "animacao"]:
            if key in active_item:
                dropped_item[key] = active_item[key]

        self.items.append(dropped_item)
        self.inventory[self.selected_slot] = None

        print(f"[Engine] Item largado: {item_name} em ({drop_x:.2f}, {drop_y:.2f})")
        self.last_collected_text = f"Largaste: {item_name}"
        self.collected_text_timer = 3.0

    def activate_item(self, item):
        item_name = item.get("nome", "Item")
        alvo_tipo = item.get("alvo_tipo", "")
        alvos = list(item.get("alvos") or [])
        if not alvos and "alvo_id" in item:
            alvos = [item["alvo_id"]]

        if alvo_tipo not in ("bloco", "entidade"):
            return

        activated = False

        if alvo_tipo == "bloco":
            for alvo_id in alvos:
                try:
                    parts = alvo_id.split(",")
                    bx, by = int(float(parts[0])), int(float(parts[1]))
                except (ValueError, IndexError):
                    print(f"[Engine] Alvo inválido no item {item_name}: {alvo_id}")
                    continue

                if math.hypot(self.player_x - (bx + 0.5), self.player_y - (by + 0.5)) > 1.5:
                    continue
                if self.tile_at(bx, by) in (None, EMPTY_TILE):
                    continue  # fora do mapa ou já está aberto

                row = self.map_grid[by]
                self.map_grid[by] = row[:bx] + EMPTY_TILE + row[bx + 1:]
                self.build_light_grid()  # o bloco aberto pode ter sido uma fonte de luz
                print(f"[Engine] A usar item: {item_name} | Alvo {bx},{by} aberto com sucesso!")
                self.last_collected_text = f"Usaste: {item_name}!"
                self.collected_text_timer = 3.0
                activated = True
                break

        else:  # entidade
            for alvo_id in alvos:
                try:
                    parts = alvo_id.split(",")
                    target_x, target_y = float(parts[0]), float(parts[1])
                except (ValueError, IndexError):
                    print(f"[Engine] Alvo inválido no item {item_name}: {alvo_id}")
                    continue

                if math.hypot(self.player_x - target_x, self.player_y - target_y) > 1.5:
                    continue
                for ent in self.entities:
                    if abs(ent["x"] - target_x) < 0.3 and abs(ent["y"] - target_y) < 0.3:
                        self.entities.remove(ent)
                        print(f"[Engine] Entidade '{ent.get('nome')}' removida com {item_name}!")
                        self.last_collected_text = f"Usaste {item_name} em {ent.get('nome')}!"
                        self.collected_text_timer = 3.0
                        activated = True
                        break
                if activated:
                    break

        if activated:
            self.start_animation(item)
        else:
            self.last_collected_text = "Estás muito longe do alvo!"
            self.collected_text_timer = 2.0

    # ------------------------------------------------------------------
    # ANIMAÇÃO
    # ------------------------------------------------------------------
    def start_animation(self, item):
        name = str(item.get("animacao") or "none").lower()
        if name != "none" and name in self.animations:
            self.active_animation = name
            self.anim_frame_index = 0
            self.anim_timer = 0.0

    def update_animation(self, dt):
        if not self.active_animation:
            return
        frames = self.animations.get(self.active_animation)
        if not frames:
            self.active_animation = None
            return
        self.anim_timer += dt
        if self.anim_timer >= self.anim_speed:
            self.anim_timer -= self.anim_speed
            self.anim_frame_index += 1
            if self.anim_frame_index >= len(frames):
                self.active_animation = None
                self.anim_frame_index = 0

    # ------------------------------------------------------------------
    # RENDER 3D (desenha em render_surface, na resolução interna)
    # ------------------------------------------------------------------
    def get_wall_texture(self, tile):
        tex_name = self.map_config.get(tile, {}).get("textura")
        return self.textures.get(tex_name)

    def get_floor_strip(self, texture, ray, floor_h):
        """Faixa de 1px de largura da textura, esticada até 'floor_h' de altura.
        Guarda em cache (são poucas alturas possíveis), então custa só um blit por coluna.
        Colunas pares usam a 1ª coluna da textura e as ímpares a do meio, como era o chão original."""
        col = 0 if ray % 2 == 0 else texture.get_width() // 2
        key = (id(texture), col, floor_h)
        strip = self.floor_cache.get(key)
        if strip is None:
            column = texture.subsurface((col, 0, 1, texture.get_height()))
            strip = pygame.transform.scale(column, (1, floor_h))
            self.floor_cache[key] = strip
        return strip

    def get_tile_luminosity(self, tile):
        """Lê "luminosidade" do map_config (padrão 1.0 = normal)."""
        cfg = self.map_config.get(tile)
        if not isinstance(cfg, dict):
            return 1.0
        try:
            return max(0.05, float(cfg.get("luminosidade", 1.0)))
        except (TypeError, ValueError):
            return 1.0

    def build_light_grid(self):
        """Calcula a luminosidade efetiva de cada bloco: a própria, ou a que vazou de um vizinho
        mais luminoso (o que for maior). Refaz quando um bloco é aberto."""
        own = [[1.0 if c == EMPTY_TILE else self.get_tile_luminosity(c) for c in row]
               for row in self.map_grid]
        grid = [row[:] for row in own]

        for y, row in enumerate(self.map_grid):
            for x, c in enumerate(row):
                lum = own[y][x]
                if c == EMPTY_TILE or lum <= 1.0:
                    continue  # só blocos mais luminosos que o normal vazam luz
                excess = lum - 1.0
                for dy in range(-LIGHT_RADIUS, LIGHT_RADIUS + 1):
                    for dx in range(-LIGHT_RADIUS, LIGHT_RADIUS + 1):
                        if dx == 0 and dy == 0:
                            continue
                        ny, nx = y + dy, x + dx
                        if not (0 <= ny < len(self.map_grid) and 0 <= nx < len(self.map_grid[ny])):
                            continue
                        if self.map_grid[ny][nx] == EMPTY_TILE:
                            continue  # luz só vaza para paredes
                        dist = max(abs(dx), abs(dy))
                        spilled = 1.0 + excess * (LIGHT_BLEED ** dist)
                        if spilled > grid[ny][nx]:
                            grid[ny][nx] = spilled

        self.light_grid = grid

    def wall_shade(self, dist, light):
        """Brilho de 0.15 a 1.0 de uma parede a 'dist' de distância. light=1.0 é o escurecimento normal;
        light maior empurra o escurecimento pra mais longe, light menor traz pra mais perto."""
        return max(0.15, min(1.0, 1.0 - dist / (self.max_depth * light)))

    def cast_rays(self):
        surf = self.render_surface
        rw, rh = self.render_width, self.render_height
        half_h = rh // 2

        self.z_buffer = [float('inf')] * rw

        # Teto e chão: dois retângulos, em vez de um por coluna
        surf.fill(CEILING_COLOR, (0, 0, rw, half_h))
        surf.fill(FLOOR_COLOR, (0, half_h, rw, rh - half_h))

        if not self.map_grid:
            return

        px, py = self.player_x, self.player_y
        half_fov = self.fov / 2
        inf = float('inf')

        for ray in range(rw):
            ray_angle = self.player_angle - half_fov + ((ray + 0.5) / rw) * self.fov
            cos_a = math.cos(ray_angle)
            sin_a = math.sin(ray_angle)

            map_x = int(px)
            map_y = int(py)

            # Distância percorrida pelo raio para cruzar um bloco em cada eixo
            if cos_a == 0:
                delta_x, step_x, side_x = inf, 1, inf
            else:
                delta_x = abs(1 / cos_a)
                if cos_a < 0:
                    step_x, side_x = -1, (px - map_x) * delta_x
                else:
                    step_x, side_x = 1, (map_x + 1.0 - px) * delta_x

            if sin_a == 0:
                delta_y, step_y, side_y = inf, 1, inf
            else:
                delta_y = abs(1 / sin_a)
                if sin_a < 0:
                    step_y, side_y = -1, (py - map_y) * delta_y
                else:
                    step_y, side_y = 1, (map_y + 1.0 - py) * delta_y

            # DDA: avança de bloco em bloco até bater numa parede ou sair do mapa
            side = 0
            hit_tile = None
            while True:
                if side_x < side_y:
                    side_x += delta_x
                    map_x += step_x
                    side = 0
                else:
                    side_y += delta_y
                    map_y += step_y
                    side = 1

                tile = self.tile_at(map_x, map_y)
                if tile is None:
                    break  # saiu do mapa
                if tile != EMPTY_TILE:
                    hit_tile = tile
                    break

            # Distância real ao longo do raio
            dist = (side_x - delta_x) if side == 0 else (side_y - delta_y)
            dist = max(dist, 0.0001)
            # Correção do olho de peixe: projeta no eixo da câmara
            perp = max(dist * math.cos(ray_angle - self.player_angle), 0.0001)
            self.z_buffer[ray] = perp

            if hit_tile is None:
                continue

            line_h = int(rh / perp)
            draw_start = half_h - line_h // 2
            top = max(0, draw_start)
            bottom = min(rh, draw_start + line_h)
            vis_h = bottom - top
            if vis_h <= 0:
                continue

            shade = self.wall_shade(perp, self.light_grid[map_y][map_x])
            shade_val = int(255 * shade)

            texture = self.get_wall_texture(hit_tile)
            if texture is None:
                # Sem textura definida: parede lisa, pra não ficar invisível
                c = int(150 * shade)
                surf.fill((c, c, c), (ray, top, 1, vis_h))
                continue

            # Chão espelhado: a textura da parede esticada no chão, embaixo dela
            if self.settings["mirror_floor"] and bottom < rh:
                surf.blit(self.get_floor_strip(texture, ray, rh - bottom), (ray, bottom))

            # Em que ponto da parede o raio bateu (coluna da textura)
            if side == 0:
                wall_x = py + dist * sin_a
            else:
                wall_x = px + dist * cos_a
            wall_x -= math.floor(wall_x)

            tex_w, tex_h = texture.get_size()
            tex_x = int(wall_x * tex_w)
            if (side == 0 and cos_a > 0) or (side == 1 and sin_a < 0):
                tex_x = tex_w - 1 - tex_x  # evita textura espelhada
            tex_x = max(0, min(tex_w - 1, tex_x))

            # Quando a parede é mais alta que a tela, recorta a textura (em vez de espremer)
            src_y = max(0, min(tex_h - 1, int((top - draw_start) * tex_h / line_h)))
            src_h = max(1, min(tex_h - src_y, int(vis_h * tex_h / line_h)))

            column = texture.subsurface((tex_x, src_y, 1, src_h))
            column = pygame.transform.scale(column, (1, vis_h))
            if shade_val < 255:
                column.fill((shade_val, shade_val, shade_val), special_flags=BLEND_RGB_MULT)
            surf.blit(column, (ray, top))

    def draw_sprites_and_entities(self):
        """Itens e entidades juntos, do mais longe pro mais perto, respeitando o Z-Buffer."""
        surf = self.render_surface
        rw, rh = self.render_width, self.render_height

        renderables = []
        for item in self.items:
            if not item.get("collected", False):
                renderables.append((item["x"], item["y"], item.get("texture"), 0.5))
        for ent in self.entities:
            renderables.append((ent["x"], ent["y"], ent.get("texture"), 1.0))

        if not renderables:
            return

        renderables.sort(
            key=lambda o: (o[0] - self.player_x) ** 2 + (o[1] - self.player_y) ** 2,
            reverse=True
        )

        half_fov = self.fov / 2
        for x, y, tex_name, scale_factor in renderables:
            texture = self.textures.get(tex_name)
            if texture is None:
                continue

            dx = x - self.player_x
            dy = y - self.player_y

            sprite_angle = math.atan2(dy, dx) - self.player_angle
            sprite_angle = (sprite_angle + math.pi) % (2 * math.pi) - math.pi
            if abs(sprite_angle) >= half_fov + 0.5:
                continue

            fixed_dist = math.hypot(dx, dy) * math.cos(sprite_angle)
            if fixed_dist < 0.1:
                continue

            tex_w, tex_h = texture.get_size()
            sprite_h = min(int((rh / fixed_dist) * scale_factor), rh * 3)
            if sprite_h < 1:
                continue
            sprite_w = max(1, int(sprite_h * tex_w / tex_h))

            screen_x = int(rw / 2 + (sprite_angle / half_fov) * (rw / 2) - sprite_w / 2)
            screen_y = rh // 2 - sprite_h // 2
            if scale_factor == 0.5:
                screen_y += int(sprite_h * 0.2)  # itens ficam mais perto do chão

            # Só escala a parte que aparece na tela (sprite muito perto fica gigante)
            x0 = max(0, screen_x)
            x1 = min(rw, screen_x + sprite_w)
            if x0 >= x1:
                continue

            tex_x0 = max(0, min(tex_w - 1, int((x0 - screen_x) * tex_w / sprite_w)))
            tex_x1 = max(tex_x0 + 1, min(tex_w, int(math.ceil((x1 - screen_x) * tex_w / sprite_w))))
            region = texture.subsurface((tex_x0, 0, tex_x1 - tex_x0, tex_h))
            scaled = pygame.transform.scale(region, (x1 - x0, sprite_h))

            # Desenha em "faixas" contínuas que não estão atrás de parede
            run_start = None
            for stripe in range(x0, x1 + 1):
                visible = stripe < x1 and fixed_dist < self.z_buffer[stripe]
                if visible and run_start is None:
                    run_start = stripe
                elif not visible and run_start is not None:
                    surf.blit(scaled, (run_start, screen_y),
                              (run_start - x0, 0, stripe - run_start, sprite_h))
                    run_start = None

    def present_world(self):
        """Estica a superfície interna para a janela inteira."""
        pygame.transform.scale(self.render_surface, (self.screen_width, self.screen_height), self.screen)

    # ------------------------------------------------------------------
    # HUD / MENU (desenhados na resolução da janela)
    # ------------------------------------------------------------------
    def draw_menu(self):
        self.screen.fill((0, 0, 0))
        cx = self.screen_width // 2

        title_surf = self.font.render("MazeRay - Ray Casting Engine", True, (255, 255, 255))
        self.screen.blit(title_surf, title_surf.get_rect(center=(cx, 120)))

        if self.in_settings:
            self.draw_settings()
            return

        if self.available_games:
            current = self.available_games[self.selected_game_idx]
            map_surf = self.font_small.render(f"Mapa: {current}", True, (0, 255, 255))
            self.screen.blit(map_surf, map_surf.get_rect(center=(cx, 170)))

        if not self.in_map_selector:
            for i, (label, _) in enumerate(self.get_menu_items()):
                color = (255, 255, 0) if i == self.selected_option else (150, 150, 150)
                text_surf = self.font_small.render(label, True, color)
                self.screen.blit(text_surf, text_surf.get_rect(center=(cx, 240 + i * 50)))
        else:
            selector_title = self.font_small.render("-- ESCOLHER MAPA --", True, (0, 255, 255))
            self.screen.blit(selector_title, selector_title.get_rect(center=(cx, 210)))

            if not self.available_games:
                none_surf = self.font_small.render("Nenhum mapa encontrado", True, (255, 80, 80))
                self.screen.blit(none_surf, none_surf.get_rect(center=(cx, 280)))

            for i, game_name in enumerate(self.available_games):
                selected = i == self.selected_game_idx
                color = (255, 255, 0) if selected else (150, 150, 150)
                text = f"> {game_name} <" if selected else game_name
                text_surf = self.font_small.render(text, True, color)
                self.screen.blit(text_surf, text_surf.get_rect(center=(cx, 280 + i * 40)))

            back_surf = self.font_small.render("Pressiona ENTER ou ESC para voltar", True, (100, 100, 100))
            self.screen.blit(back_surf, back_surf.get_rect(center=(cx, self.screen_height - 120)))

        if self.menu_message:
            msg_surf = self.font_small.render(self.menu_message, True, (255, 80, 80))
            self.screen.blit(msg_surf, msg_surf.get_rect(center=(cx, self.screen_height - 90)))

        hint_surf = self.font_small.render("Usa W/S para navegar, ENTER para selecionar", True, (100, 100, 100))
        self.screen.blit(hint_surf, hint_surf.get_rect(center=(cx, self.screen_height - 60)))

    def draw_player_hand(self):
        """Desenha na mão o item estático ou a animação em execução."""
        texture_to_draw = None

        frames = self.animations.get(self.active_animation) if self.active_animation else None
        if frames:
            texture_to_draw = frames[min(self.anim_frame_index, len(frames) - 1)]
        else:
            active_item = self.inventory[self.selected_slot]
            if active_item is not None:
                texture_to_draw = self.textures.get(active_item.get("texture"))

        if texture_to_draw:
            hand_size = 150
            scaled_hand = pygame.transform.scale(texture_to_draw, (hand_size, hand_size))
            hand_x = self.screen_width - hand_size - 60
            hand_y = self.screen_height - hand_size - 70
            self.screen.blit(scaled_hand, (hand_x, hand_y))

    def draw_inventory(self):
        if not self.inventory_visible:
            return

        slot_size = 60
        slot_margin = 10
        total_width = (slot_size * 5) + (slot_margin * 4)
        start_x = (self.screen_width - total_width) // 2
        start_y = self.screen_height - slot_size - 20

        for i in range(5):
            x = start_x + i * (slot_size + slot_margin)
            y = start_y
            slot_rect = pygame.Rect(x, y, slot_size, slot_size)
            item = self.inventory[i]

            bg_color = (30, 30, 40) if item is None else (50, 50, 70)
            if i == self.selected_slot:
                border_color = (0, 255, 255)
            else:
                border_color = (255, 215, 0) if item is not None else (100, 100, 100)
            pygame.draw.rect(self.screen, bg_color, slot_rect)
            pygame.draw.rect(self.screen, border_color, slot_rect, 2)

            num_surf = self.font_small.render(str(i + 1), True, (150, 150, 150))
            self.screen.blit(num_surf, (x + 5, y + 3))

            if item is not None:
                texture = self.textures.get(item.get("texture"))
                if texture:
                    icon = pygame.transform.scale(texture, (slot_size - 16, slot_size - 16))
                    self.screen.blit(icon, (x + 8, y + 8))
                else:
                    item_name = item.get("nome", "Item")
                    name_surf = self.font_small.render(item_name[:4], True, (255, 255, 255))
                    name_rect = name_surf.get_rect(center=(x + slot_size // 2, y + slot_size // 2 + 5))
                    self.screen.blit(name_surf, name_rect)

                key_hint = item.get("tecla", "")
                if key_hint:
                    key_surf = self.font_small.render(f"[{key_hint.upper()}]", True, (0, 255, 255))
                    self.screen.blit(key_surf, (x + slot_size - 28, y + slot_size - 18))

    def draw_hud_notifications(self, dt):
        """Avisos de itens e mensagens no canto inferior esquerdo."""
        if self.collected_text_timer > 0:
            self.collected_text_timer -= dt

            text_surf = self.font_small.render(self.last_collected_text, True, (0, 255, 150))
            text_rect = text_surf.get_rect(bottomleft=(20, self.screen_height - 20))

            bg_rect = text_rect.inflate(16, 10)
            bg_surface = pygame.Surface(bg_rect.size)
            bg_surface.set_alpha(180)
            bg_surface.fill((10, 10, 15))

            self.screen.blit(bg_surface, bg_rect.topleft)
            self.screen.blit(text_surf, text_rect)

    def draw_fps(self):
        if self.show_fps:
            fps_surf = self.font_small.render(f"FPS: {self.clock.get_fps():.1f}", True, (0, 255, 0))
            self.screen.blit(fps_surf, (10, 10))

    # ------------------------------------------------------------------
    # LOOP PRINCIPAL
    # ------------------------------------------------------------------
    def run(self):
        running = True
        print("[Engine] A iniciar motor...")

        while running:
            # Limita o dt pra não teleportar quando a janela trava / arrasta
            dt = min(self.clock.tick(self.config.get("clock", 60)) / 1000.0, 0.05)

            for event in pygame.event.get():
                if event.type == QUIT:
                    running = False
                elif event.type == KEYDOWN:
                    if self.state == "MENU":
                        if not self.handle_menu_keydown(event.key):
                            running = False
                    else:
                        self.handle_game_keydown(event.key)

            if self.state == "MENU":
                self.draw_menu()
            else:
                self.handle_input(dt)
                self.update_animation(dt)
                self.cast_rays()
                self.draw_sprites_and_entities()
                self.present_world()
                self.draw_player_hand()
                self.draw_inventory()
                self.draw_hud_notifications(dt)
                self.draw_fps()

            pygame.display.flip()

        if self.settings_dirty:
            self.save_config()
        pygame.quit()


if __name__ == "__main__":
    engine = Engine()
    engine.run()
