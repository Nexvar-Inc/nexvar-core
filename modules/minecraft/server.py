import asyncio, json, time
from pathlib import Path
import discord
from mcstatus import JavaServer

class Manager:
    def __init__(self, root, config):
        self.root = root
        self.mc_config = config['minecraft']
        self.ph_config = config['porthole']
        (root / 'logs').mkdir(exist_ok=True)
        self.mc = self.ph = None
        self.lock = asyncio.Lock()
        self.state = 'OFFLINE'
        self.code = self.lobby = self.steam = None
        self.relay = None
        self.players = None
        self.empty_since = None
        self.started = None
        self.error = ''
        self.readers = set()
        self.retry_at = 0

    @staticmethod
    def alive(p): return p is not None and p.returncode is None

    async def spawn(self, args, cwd, name):
        p = await asyncio.create_subprocess_exec(*args, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        t = asyncio.create_task(self.read(p, name))
        self.readers.add(t)
        t.add_done_callback(self.readers.discard)
        return p

    async def read(self, p, name):
        with (self.root / 'logs' / f'{name}.log').open('a', buffering=1) as f:
            while line := await p.stdout.readline():
                s = line.decode(errors='replace').strip()
                if name == 'porthole':
                    try: e = json.loads(s)
                    except ValueError: e = {}
                    if isinstance(e, dict):
                        k = e.get('event')
                        if k == 'tick': continue
                        if p is self.ph:
                            if k == 'static_code': self.code = e.get('code')
                            elif k == 'lobby_ready': self.lobby = e.get('lobby_id')
                            elif k == 'steam_id': self.steam = e.get('steam_id')
                            elif k == 'relay': self.relay = e.get('available')
                f.write(s + '\n')

    async def ping(self):
        return await asyncio.wait_for(JavaServer(self.mc_config['host'], self.mc_config['port']).async_status(), 5)

    async def tunnel(self):
        self.code = self.lobby = self.steam = self.relay = None
        binary = Path(self.ph_config['binary']).expanduser().resolve()
        self.ph = await self.spawn([str(binary), '--json', 'expose', f"tcp/{self.mc_config['host']}:{self.mc_config['port']}", '--visibility', self.ph_config['visibility'], '--max-peers', str(self.ph_config['max_peers']), '--game-name', self.ph_config['game_name']], binary.parent, 'porthole')
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if not self.alive(self.ph): raise RuntimeError('Porthole завершился')
            if self.code and self.lobby: return
            await asyncio.sleep(.5)
        raise RuntimeError('Porthole не выдал код и lobby_ready')

    async def start(self):
        async with self.lock:
            if self.alive(self.mc): return 'Minecraft уже запущен.'
            self.state, self.error = 'STARTING', ''
            self.players = self.empty_since = None
            try:
                # Do not start a second server if the address already answers.
                try: await self.ping()
                except Exception: pass
                else: raise RuntimeError('На порту уже отвечает другой Minecraft; останови его вручную')
                self.mc = await self.spawn(self.mc_config['command'], Path(self.mc_config['directory']).expanduser(), 'minecraft')
                deadline = time.monotonic() + self.mc_config['startup_timeout']
                while time.monotonic() < deadline:
                    if not self.alive(self.mc): raise RuntimeError('Minecraft завершился при загрузке')
                    try:
                        status = await self.ping()
                        self.players = (status.players.online, status.players.max)
                        break
                    except Exception: await asyncio.sleep(2)
                else: raise RuntimeError('Minecraft не ответил вовремя')
                self.started = time.monotonic()
                self.state = 'CONNECTING'
                try: await self.tunnel()
                except Exception as exc:
                    await self.close_process(self.ph, 'quit', 10)
                    self.error = str(exc)
                    self.state = 'DEGRADED'
                    self.retry_at = time.monotonic() + 30
                    return 'Minecraft запущен, Porthole недоступен. Повторю попытку.'
                self.state = 'ONLINE'
                return 'Minecraft и лобби Porthole запущены.'
            except Exception as exc:
                self.error = str(exc)
                await self.close_process(self.mc, 'stop', 60)
                self.state = 'ERROR'
                return 'Ошибка запуска: ' + self.error

    async def close_process(self, p, command, timeout):
        if not self.alive(p): return
        try:
            p.stdin.write((command+'\n').encode()); await p.stdin.drain()
        except (BrokenPipeError, ConnectionResetError): pass
        try: await asyncio.wait_for(p.wait(), timeout)
        except asyncio.TimeoutError:
            if self.alive(p): p.terminate()
            try: await asyncio.wait_for(p.wait(), 15)
            except asyncio.TimeoutError:
                if self.alive(p): p.kill()
                await p.wait()

    async def stop_locked(self):
        self.state = 'STOPPING'
        await self.close_process(self.ph, 'quit', 10)
        await self.close_process(self.mc, 'stop', 60)
        self.mc = self.ph = None
        self.code = self.lobby = self.steam = self.relay = None
        self.players = self.empty_since = self.started = None
        self.state, self.error = 'OFFLINE', ''
        return 'Сервер остановлен.'

    async def stop(self):
        async with self.lock: return await self.stop_locked()

    async def poll(self):
        if self.lock.locked(): return
        async with self.lock:
            if not self.alive(self.mc):
                if self.mc is not None:
                    await self.close_process(self.ph, 'quit', 10)
                    self.mc = self.ph = None
                    self.code = self.lobby = self.players = self.empty_since = None
                    self.state, self.error = 'ERROR', 'Minecraft неожиданно завершился'
                return
            try:
                s = await self.ping()
                self.players = (s.players.online, s.players.max)
                if s.players.online: self.empty_since = None
                elif self.empty_since is None: self.empty_since = time.monotonic()
            except Exception:
                self.players = self.empty_since = None
            if self.empty_since is not None and time.monotonic()-self.empty_since >= self.mc_config['idle_minutes']*60:
                await self.stop_locked(); return
            if not self.alive(self.ph) and time.monotonic() >= self.retry_at:
                self.state = 'CONNECTING'
                try:
                    await self.tunnel(); self.error = ''
                except Exception as exc:
                    await self.close_process(self.ph, 'quit', 10)
                    self.error = str(exc); self.retry_at = time.monotonic()+30
            self.state = ('DEGRADED' if not self.alive(self.ph) or not self.lobby or self.players is None else 'IDLE' if self.empty_since is not None else 'ONLINE')

    def embed(self):
        colors = {'ONLINE':0x57f287,'IDLE':0xfaa61a,'ERROR':0xed4245,'OFFLINE':0x747f8d}
        e = discord.Embed(title='⛏ Minecraft 1.20.1 Fabric', color=colors.get(self.state,0x5865f2))
        e.add_field(name='Статус',value=self.state)
        e.add_field(name='Игроки',value=f'{self.players[0]} / {self.players[1]}' if self.players is not None else '—')
        e.add_field(name='Porthole',value='Лобби создано' if self.alive(self.ph) and self.lobby else 'Не готов')
        e.add_field(name='Relay',value={True:'Доступен',False:'Недоступен',None:'Неизвестно'}[self.relay])
        if self.empty_since is not None:
            left=max(0,int(self.mc_config['idle_minutes']*60-(time.monotonic()-self.empty_since)))
            e.add_field(name='До автоотключения',value=f'{left//60:02}:{left%60:02}')
        if self.alive(self.ph) and self.lobby and self.code:
            e.add_field(name='Код Porthole',value=f'`{self.code}`',inline=False)
            e.add_field(name='Подключение',value=f'`lobby:{self.lobby}`\n`steam://joinlobby/4963920/{self.lobby}/{self.steam}` (экспериментальная ссылка)\nПосле подключения Porthole: `127.0.0.1:{self.mc_config["port"]}`',inline=False)
        if self.error: e.add_field(name='Ошибка',value=self.error[:1000],inline=False)
        e.timestamp=discord.utils.utcnow(); return e

