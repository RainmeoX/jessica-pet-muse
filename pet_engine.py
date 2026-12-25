# -*- coding: utf-8 -*-
"""pet_engine.py —— Shimeji 式行为引擎

把桌宠从"原地播动画"变成"真的在屏幕上活动"。对标 Shimeji-ee / Shimeji Desktop /
Petfolio 的行为集，挑出在 Tkinter + PNG 序列帧上能真实落地的这些：

    stand  站着东张西望
    sit    坐下
    lie    躺下
    sleep  睡着
    walk   沿地面走
    run    沿地面跑
    climb  贴着屏幕左/右墙上下爬
    ceiling 挂在天花板上横着走
    fall   被抛出后自由落体（带地面回弹）
    chase  追鼠标
    drag   被手指/鼠标拎着

纯逻辑，不碰 tkinter、不碰 PIL。主程序每个 tick 调 update()，拿
(state, x, y, facing, transform) 自己去摆窗口、换帧。

坐标约定：x / y 是**窗口左上角**，所以可活动范围是
    left .. right-size,  top .. bottom-size
"""

import random
import time

GRAVITY = 2600.0        # px/s^2
BOUNCE = 0.34           # 触地反弹保留比例
BOUNCE_MIN = 220.0      # 低于这个速度就不再弹了，直接站稳
WALK_SPEED = (45.0, 85.0)
RUN_SPEED = (140.0, 215.0)
CHASE_SPEED = 150.0


class PetEngine:
    def __init__(self, screen, size, rng=None):
        """screen = (left, top, right, bottom) 可用工作区，size = 角色边长。"""
        left, top, right, bottom = screen
        self.left = float(left)
        self.top = float(top)
        self.right = float(right - size)
        self.bottom = float(bottom - size)
        self.size = float(size)
        self.rng = rng or random.Random()

        self.x = self.rng.uniform(self.left, max(self.left, self.right))
        self.y = self.bottom
        self.vx = 0.0
        self.vy = 0.0
        self.facing = 1                 # 1 朝右, -1 朝左
        self.transform = "none"         # none / flip / rot90 / rot180
        self.state = "stand"
        self.side = "left"
        self.timer = self.rng.uniform(1.2, 3.0)
        self.dragging = False
        self.enabled = True
        self._pause_until = 0.0
        self._drag_hist = []
        self._note = ""

    def pause(self, sec):
        """被点一下、说话、播一次性动画时，先别乱跑。"""
        self._pause_until = max(self._pause_until, time.time() + float(sec))

    # ------------------------------------------------------------ 主循环
    def update(self, dt, mouse=None, allow_move=True):
        if not self.enabled or dt <= 0:
            return
        if time.time() < self._pause_until:
            return
        dt = min(dt, 0.1)
        if self.dragging:
            return
        self.timer -= dt
        fn = getattr(self, "_st_" + self.state, None)
        if fn:
            fn(dt, mouse, allow_move)
        if self.timer <= 0 and self.state not in ("fall", "drag"):
            self._decide(mouse, allow_move)

    def bounds(self):
        return int(round(self.x)), int(round(self.y))

    @property
    def anim_hint(self):
        """给主程序的动画组建议，主程序仍可覆盖。"""
        return {
            "stand": "idle",
            "sit": "sit",
            "lie": "sit",
            "sleep": "sleep",
            "walk": "move",
            "run": "move",
            "climb": "move",
            "ceiling": "move",
            "fall": "move",
            "chase": "move",
            "drag": "interact",
        }.get(self.state, "idle")

    def resize(self, screen, size):
        left, top, right, bottom = screen
        self.left, self.top = float(left), float(top)
        self.right, self.bottom = float(right - size), float(bottom - size)
        self.size = float(size)
        self.x = min(max(self.x, self.left), self.right)
        self.y = min(max(self.y, self.top), self.bottom)

    # ------------------------------------------------------------ 地面三态
    def _st_stand(self, dt, mouse, allow):
        self.y = self.bottom
        self.transform = "none"

    def _st_sit(self, dt, mouse, allow):
        self.y = self.bottom
        self.transform = "none"

    def _st_lie(self, dt, mouse, allow):
        self.y = self.bottom
        self.transform = "none"

    def _st_sleep(self, dt, mouse, allow):
        self.y = self.bottom
        self.transform = "none"

    def _st_walk(self, dt, mouse, allow):
        if allow:
            self.x += self.vx * dt
        self.y = self.bottom
        self.transform = "flip" if self.facing < 0 else "none"
        if self.x <= self.left:
            self.x = self.left
            self.vx = abs(self.vx)
            self.facing = 1
        elif self.x >= self.right:
            self.x = self.right
            self.vx = -abs(self.vx)
            self.facing = -1

    def _st_run(self, dt, mouse, allow):
        self._st_walk(dt, mouse, allow)

    # ------------------------------------------------------------ 爬墙 / 天花板
    def _st_climb(self, dt, mouse, allow):
        if allow:
            self.y += self.vy * dt
        self.x = self.left if self.side == "left" else self.right
        self.transform = "rot90"
        self.facing = 1 if self.side == "left" else -1
        if self.y <= self.top:                       # 爬到顶 → 转天花板
            self.y = self.top
            self.state = "ceiling"
            self.transform = "rot180"
            self.vx = 70.0 if self.side == "left" else -70.0
            self.facing = 1 if self.side == "left" else -1
            self.timer = self.rng.uniform(2.0, 6.0)
        elif self.y >= self.bottom:                  # 滑回地面
            self.y = self.bottom
            self._to_ground()

    def _st_ceiling(self, dt, mouse, allow):
        if allow:
            self.x += self.vx * dt
        self.y = self.top
        self.transform = "rot180"
        if self.x <= self.left or self.x >= self.right:
            self.x = min(max(self.x, self.left), self.right)
            self._drop(-self.vx * 0.5)

    def start_climb(self):
        self.side = self.rng.choice(("left", "right"))
        self.state = "climb"
        self.transform = "rot90"
        self.facing = 1 if self.side == "left" else -1
        self.vx = 0.0
        self.vy = -self.rng.uniform(110.0, 190.0)
        self.x = self.left if self.side == "left" else self.right
        self.y = self.bottom
        self.timer = 999.0          # 一直爬，到顶或滑到底自己结束

    # ------------------------------------------------------------ 下落 / 追鼠标
    def _st_fall(self, dt, mouse, allow):
        self.vy += GRAVITY * dt
        self.y += self.vy * dt
        if allow:
            self.x += self.vx * dt
        self.transform = "none"
        if self.x < self.left:
            self.x = self.left
            self.vx = abs(self.vx) * 0.6
        elif self.x > self.right:
            self.x = self.right
            self.vx = -abs(self.vx) * 0.6
        if self.y >= self.bottom:
            self.y = self.bottom
            if self.vy > BOUNCE_MIN:                 # 还够快 → 弹一下
                self.vy = -self.vy * BOUNCE
                self.vx *= 0.72
                self.timer = 1.0
            else:
                self._to_ground()

    def _st_chase(self, dt, mouse, allow):
        if not mouse:
            self._to_ground()
            return
        mx = mouse[0]
        cx = self.x + self.size / 2.0
        dx = mx - cx
        if abs(dx) < 24:                             # 追到了
            self._to_ground()
            return
        step = CHASE_SPEED if abs(dx) > 120 else CHASE_SPEED * 0.55
        if allow:
            self.x += (step if dx > 0 else -step) * dt
        self.x = min(max(self.x, self.left), self.right)
        self.y = self.bottom
        self.facing = 1 if dx > 0 else -1
        self.transform = "flip" if self.facing < 0 else "none"

    def _st_drag(self, dt, mouse, allow):
        pass

    # ------------------------------------------------------------ 转移
    def _to_ground(self):
        self.state = "stand"
        self.vx = 0.0
        self.vy = 0.0
        self.y = self.bottom
        self.transform = "none"
        self.timer = self.rng.uniform(1.2, 3.6)

    def _drop(self, vx=None):
        self.state = "fall"
        self.vy = 60.0 if vx is None else 120.0
        self.vx = self.rng.uniform(-70.0, 70.0) if vx is None else float(vx)
        self.transform = "none"
        self.timer = 999.0

    def _decide(self, mouse, allow):
        r = self.rng.random()
        s = self.state

        if s in ("stand", "walk", "run"):
            if r < 0.28:
                self._to_ground()
            elif r < 0.50:
                self.state = "walk"
                self.vx = self.rng.choice((-1, 1)) * self.rng.uniform(*WALK_SPEED)
                self.facing = 1 if self.vx > 0 else -1
                self.timer = self.rng.uniform(2.5, 7.0)
            elif r < 0.64:
                self.state = "run"
                self.vx = self.rng.choice((-1, 1)) * self.rng.uniform(*RUN_SPEED)
                self.facing = 1 if self.vx > 0 else -1
                self.timer = self.rng.uniform(1.6, 4.0)
            elif r < 0.75:
                self.state = "sit"
                self.timer = self.rng.uniform(4.0, 10.0)
            elif r < 0.83:
                self.state = "lie"
                self.timer = self.rng.uniform(6.0, 14.0)
            elif r < 0.90:
                self.start_climb()
            elif r < 0.95:
                self._drop()
            elif mouse and allow:
                self.state = "chase"
                self.timer = self.rng.uniform(2.5, 5.0)
            else:
                self._to_ground()

        elif s in ("sit", "lie", "sleep"):
            if s == "lie" and r < 0.55:
                self.state = "sleep"
                self.timer = self.rng.uniform(10.0, 25.0)
            else:
                self._to_ground()

        elif s == "ceiling":
            self._drop()

        else:
            self._to_ground()

    # ------------------------------------------------------------ 拖拽接口
    def begin_drag(self):
        self.dragging = True
        self.state = "drag"
        self.vx = self.vy = 0.0
        self._drag_hist = [(time.time(), self.x, self.y)]

    def drag_to(self, x, y):
        self.x = min(max(float(x), self.left), self.right)
        self.y = min(max(float(y), self.top), self.bottom)
        self._drag_hist.append((time.time(), self.x, self.y))
        if len(self._drag_hist) > 6:
            self._drag_hist.pop(0)

    def cancel_drag(self):
        """按下但没拖动（只是点了一下），回到地面站着，别掉下去。"""
        self.dragging = False
        self._drag_hist = []
        self.state = "stand"
        self.vx = self.vy = 0.0
        self.y = min(self.y, self.bottom)
        self.transform = "none"
        self.timer = 2.5

    def end_drag(self):
        """松手：拿最近 0.1~0.2 秒的位移估速度，然后抛出去。"""
        self.dragging = False
        vx = 0.0
        if len(self._drag_hist) >= 2:
            t0, x0, y0 = self._drag_hist[0]
            t1, x1, y1 = self._drag_hist[-1]
            dt = max(t1 - t0, 1e-3)
            if dt <= 0.35:
                vx = (x1 - x0) / dt
                vx = max(-1200.0, min(1200.0, vx))
        self.state = "fall"
        self.vy = 80.0
        self.vx = vx
        self.timer = 999.0
        self._drag_hist = []
