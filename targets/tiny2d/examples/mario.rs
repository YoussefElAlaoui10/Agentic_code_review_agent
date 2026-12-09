use tiny2d::prelude::*;

struct RectObj {
    pos: Vec2,
    size: Vec2,
    color: Color,
}

// New: simple moving platform with sinusoidal motion
enum Axis {
    Horizontal,
    Vertical,
}

struct MovingPlatform {
    base: Vec2,
    size: Vec2,
    color: Color,
    axis: Axis,
    amplitude: f32,
    speed: f32,
    phase: f32,
    // runtime
    pos: Vec2,
    prev_pos: Vec2,
}

struct MarioGame {
    player: RectObj,
    vel: Vec2,
    on_ground: bool,
    platforms: Vec<RectObj>,
    moving_platforms: Vec<MovingPlatform>,
    end_flag: RectObj,
    spawn_point: Vec2,
    // camera / level bounds for side-scrolling
    camera_pos: Vec2,
    level_min_x: f32,
    level_max_x: f32,
    cam_follow_speed: f32,
    // tuning
    gravity: f32,
    move_speed: f32,
    sprint_mult: f32,
    jump_vel: f32,
    accel_ground: f32,
    accel_air: f32,
    drag_ground: f32,
    // NEW: variable jump control and camera dead zone
    jump_cut_mult: f32,
    cam_deadzone_half: f32,
    // time accumulator for movers
    mover_time: f32,
    // Track which moving platform we're standing on (if any)
    support_mover: Option<usize>,
}

impl MarioGame {
    fn reset_level(&mut self) {
        self.player.pos = self.spawn_point;
        self.vel = Vec2::new(0.0, 0.0);
        self.on_ground = false;
        self.camera_pos = Vec2::new(self.spawn_point.x, 0.0);
        self.mover_time = 0.0;
        self.support_mover = None;
        for mp in &mut self.moving_platforms {
            mp.prev_pos = mp.base;
            mp.pos = mp.base;
        }
    }
}

impl Game for MarioGame {
    fn init(&mut self, _e: &mut Engine) {
        // camera already configured by engine; nothing else required
    }

    fn update(&mut self, e: &mut Engine) {
        let dt = e.time().dt.max(0.0);
        let input = e.input();

        // Update moving platforms first
        self.mover_time += dt;
        for mp in &mut self.moving_platforms {
            mp.prev_pos = mp.pos;
            let t = self.mover_time * mp.speed + mp.phase;
            let offset = match mp.axis {
                Axis::Horizontal => Vec2::new(mp.amplitude * t.sin(), 0.0),
                Axis::Vertical => Vec2::new(0.0, mp.amplitude * t.sin()),
            };
            mp.pos = mp.base + offset;
        }

        // Inputs
        let left = input.key_down(KeyCode::A) || input.key_down(KeyCode::Left);
        let right = input.key_down(KeyCode::D) || input.key_down(KeyCode::Right);
        let down = input.key_down(KeyCode::S) || input.key_down(KeyCode::Down);
        let jump_pressed = input.key_pressed(KeyCode::Space) || input.key_pressed(KeyCode::W) || input.key_pressed(KeyCode::Up);
        let jump_down = input.key_down(KeyCode::Space) || input.key_down(KeyCode::W) || input.key_down(KeyCode::Up);
        let jump_released = input.key_released(KeyCode::Space) || input.key_released(KeyCode::W) || input.key_released(KeyCode::Up);
        let sprint = input.key_down(KeyCode::LeftShift) || input.key_down(KeyCode::RightShift);
        let _ = down; // reserved for drop/fast-fall later

        // Target horizontal speed
        let dir = (right as i32 - left as i32) as f32;
        let max_speed = self.move_speed * if sprint { self.sprint_mult } else { 1.0 };
        let target_vx = dir * max_speed;
        let accel = if self.on_ground { self.accel_ground } else { self.accel_air };

        // Accelerate towards target velocity on X
        self.vel.x = approach(self.vel.x, target_vx, accel * dt);

        // Optional ground drag when not pressing input
        if self.on_ground && dir.abs() < f32::EPSILON {
            self.vel.x = approach(self.vel.x, 0.0, self.drag_ground * dt);
        }

        // Jump
        if jump_pressed && self.on_ground {
            self.vel.y = self.jump_vel;
            self.on_ground = false;
            self.support_mover = None; // detach when jumping
        }

        // Gravity
        self.vel.y += self.gravity * dt;

        // Variable jump height: cut upward velocity on release
        if !jump_down && jump_released && self.vel.y > 0.0 {
            self.vel.y *= self.jump_cut_mult;
        }

        // Integrate and resolve collisions (swept/separate axis)
        let mut new_pos = self.player.pos;
        let prev_player_pos = self.player.pos; // track last frame's position for platform push-up logic

        // Move X
        new_pos.x += self.vel.x * dt;
        let mut hit_x = false;
        for p in &self.platforms {
            if aabb_overlap(new_pos, self.player.size, p.pos, p.size) {
                let (px_l, px_r, _, _) = rect_edges(p.pos, p.size);
                let (pl_l, pl_r, _, _) = rect_edges(new_pos, self.player.size);
                if self.vel.x > 0.0 {
                    // moving right: clamp to left side of platform
                    new_pos.x = px_l - (pl_r - new_pos.x);
                } else if self.vel.x < 0.0 {
                    // moving left: clamp to right side of platform
                    new_pos.x = px_r + (new_pos.x - pl_l);
                }
                hit_x = true;
            }
        }
        // X vs moving platforms
        for (i, mp) in self.moving_platforms.iter().enumerate() {
            // If we're riding near the top surface of this platform (or already attached),
            // skip horizontal resolution so an ascending platform doesn't shove us sideways.
            let (_, _, pl_b_x, _) = rect_edges(Vec2::new(new_pos.x, self.player.pos.y), self.player.size);
            let (_, _, _mx_b, mx_t) = rect_edges(mp.pos, mp.size);
            let mp_dy = mp.pos.y - mp.prev_pos.y;
            let mut top_eps = 8.0 + mp_dy.max(0.0) * 3.0;
            if i == 1 { top_eps += 6.0; } // extra forgiveness for the second (vertical) mover
            if self.support_mover == Some(i) || pl_b_x >= mx_t - top_eps {
                continue;
            }

            if aabb_overlap(new_pos, self.player.size, mp.pos, mp.size) {
                let (px_l, px_r, _, _) = rect_edges(mp.pos, mp.size);
                let (pl_l, pl_r, _, _) = rect_edges(new_pos, self.player.size);
                if self.vel.x > 0.0 {
                    new_pos.x = px_l - (pl_r - new_pos.x);
                } else if self.vel.x < 0.0 {
                    new_pos.x = px_r + (new_pos.x - pl_l);
                }
                hit_x = true;
            }
        }
        if hit_x { self.vel.x = 0.0; }

        // Move Y
        new_pos.y += self.vel.y * dt;
        let mut hit_y = false;
        let mut landed = false;
        let mut landed_on_static = false;
        let mut landed_on_mover: Option<usize> = None;

        for p in &self.platforms {
            if aabb_overlap(new_pos, self.player.size, p.pos, p.size) {
                let (_, _, px_b, px_t) = rect_edges(p.pos, p.size);
                let (_, _, pl_b, pl_t) = rect_edges(new_pos, self.player.size);
                if self.vel.y > 0.0 {
                    // moving up: hit underside
                    new_pos.y = px_b - (pl_t - new_pos.y);
                } else if self.vel.y < 0.0 {
                    // moving down: land on top
                    new_pos.y = px_t + (new_pos.y - pl_b);
                    landed = true;
                    landed_on_static = true;
                }
                hit_y = true;
            }
        }
        // Y vs moving platforms (enumerate to know which platform)
        for (i, mp) in self.moving_platforms.iter().enumerate() {
            if aabb_overlap(new_pos, self.player.size, mp.pos, mp.size) {
                let (_, _, px_b, px_t) = rect_edges(mp.pos, mp.size);
                let (_, _, pl_b, pl_t) = rect_edges(new_pos, self.player.size);
                if self.vel.y > 0.0 {
                    new_pos.y = px_b - (pl_t - new_pos.y);
                    hit_y = true;
                } else if self.vel.y < 0.0 {
                    new_pos.y = px_t + (new_pos.y - pl_b);
                    landed = true;
                    hit_y = true;
                    landed_on_mover = Some(i);
                } else {
                    // Player not moving vertically, but platform may be moving up into the player.
                    let (_, _, prev_pl_b, _) = rect_edges(prev_player_pos, self.player.size);
                    let (_, _, _, prev_px_t) = rect_edges(mp.prev_pos, mp.size);
                    let mp_dy = mp.pos.y - mp.prev_pos.y;
                    if mp_dy > 0.0 {
                        // More tolerant stick epsilon when ascending and the player is moving horizontally
                        let support_eps = 10.0 + mp_dy.abs() * 1.5;
                        if prev_pl_b <= prev_px_t + support_eps && prev_pl_b >= prev_px_t - support_eps {
                            let player_half_h = self.player.size.y * 0.5;
                            new_pos.y = px_t + player_half_h;
                            landed = true;
                            hit_y = true;
                            landed_on_mover = Some(i);
                        }
                    }
                }
            }
        }

        // Additional support snap for moving platforms to avoid slipping when moving horizontally
        if !landed && self.vel.y <= 0.0 {
            let (pl_l, pl_r, pl_b, _) = rect_edges(new_pos, self.player.size);
            let (_, _, prev_pl_b, _) = rect_edges(prev_player_pos, self.player.size);
            let player_half_h = self.player.size.y * 0.5;
            let base_eps = 12.0; // increase base stickiness
            for (i, mp) in self.moving_platforms.iter().enumerate() {
                let (mx_l, mx_r, _mx_b, mx_t) = rect_edges(mp.pos, mp.size);
                let (_, _, _, prev_mx_t) = rect_edges(mp.prev_pos, mp.size);
                let mp_dy = mp.pos.y - mp.prev_pos.y;
                let horiz_overlap = pl_r > mx_l && pl_l < mx_r;
                let near_now = (pl_b - mx_t).abs() <= base_eps + mp_dy.max(0.0) * 2.0;
                let near_prev = (prev_pl_b - prev_mx_t).abs() <= base_eps + mp_dy.max(0.0) * 3.0;
                if horiz_overlap && (near_now || (mp_dy > 0.0 && near_prev)) {
                    new_pos.y = mx_t + player_half_h;
                    landed = true;
                    hit_y = true;
                    landed_on_mover = Some(i);
                    break;
                }
            }
        }
        if hit_y {
            self.vel.y = 0.0;
        }
        self.on_ground = landed;

        // Update support_mover based on what we landed on this frame
        if landed_on_static {
            self.support_mover = None;
        } else if let Some(i) = landed_on_mover {
            self.support_mover = Some(i);
        }

        // Continuous carry and sticking to moving platform if attached
        if self.on_ground {
            let mut carry = Vec2::new(0.0, 0.0);
            let (pl_l, pl_r, pl_b, _pl_t) = rect_edges(new_pos, self.player.size);

            if let Some(i) = self.support_mover {
                if i < self.moving_platforms.len() {
                    let mp = &self.moving_platforms[i];
                    let (mx_l, mx_r, _mx_b, mx_t) = rect_edges(mp.pos, mp.size);
                    let horiz_overlap = pl_r > mx_l && pl_l < mx_r;
                    let mp_dy = mp.pos.y - mp.prev_pos.y;
                    // Stronger stick when ascending
                    let mut stick_eps = 12.0 + mp_dy.max(0.0) * 3.5;
                    if i == 1 { stick_eps += 6.0; }
                    let near_top = (pl_b - mx_t).abs() <= stick_eps || (pl_b <= mx_t && (mx_t - pl_b) <= stick_eps);
                    if horiz_overlap && near_top {
                        carry = mp.pos - mp.prev_pos;
                        // Snap exactly to the top to avoid cumulative separation
                        new_pos.y = mx_t + self.player.size.y * 0.5;
                    } else {
                        // Before detaching, try a last-chance y-snap if we're still within tolerance
                        if horiz_overlap && (pl_b - mx_t).abs() <= stick_eps * 1.25 {
                            new_pos.y = mx_t + self.player.size.y * 0.5;
                        } else {
                            self.support_mover = None;
                        }
                    }
                } else {
                    self.support_mover = None;
                }
            }

            // Apply horizontal carry with collision re-resolution, but ignore collision against our support mover to avoid side-shove
            if carry.x.abs() > 0.0 {
                new_pos.x += carry.x;
                if carry.x > 0.0 {
                    for p in &self.platforms {
                        if aabb_overlap(new_pos, self.player.size, p.pos, p.size) {
                            let (px_l, _, _, _) = rect_edges(p.pos, p.size);
                            let (_pl_l2, pl_r2, _, _) = rect_edges(new_pos, self.player.size);
                            new_pos.x = px_l - (pl_r2 - new_pos.x);
                        }
                    }
                    for (j, mp) in self.moving_platforms.iter().enumerate() {
                        if Some(j) == self.support_mover { continue; }
                        if aabb_overlap(new_pos, self.player.size, mp.pos, mp.size) {
                            let (px_l, _, _, _) = rect_edges(mp.pos, mp.size);
                            let (_pl_l2, pl_r2, _, _) = rect_edges(new_pos, self.player.size);
                            new_pos.x = px_l - (pl_r2 - new_pos.x);
                        }
                    }
                } else {
                    for p in &self.platforms {
                        if aabb_overlap(new_pos, self.player.size, p.pos, p.size) {
                            let (_, px_r, _, _) = rect_edges(p.pos, p.size);
                            let (pl_l2, _pl_r2, _, _) = rect_edges(new_pos, self.player.size);
                            new_pos.x = px_r + (new_pos.x - pl_l2);
                        }
                    }
                    for (j, mp) in self.moving_platforms.iter().enumerate() {
                        if Some(j) == self.support_mover { continue; }
                        if aabb_overlap(new_pos, self.player.size, mp.pos, mp.size) {
                            let (_, px_r, _, _) = rect_edges(mp.pos, mp.size);
                            let (pl_l2, _pl_r2, _, _) = rect_edges(new_pos, self.player.size);
                            new_pos.x = px_r + (new_pos.x - pl_l2);
                        }
                    }
                }
            }
            // Apply upward vertical carry to stay glued to ascending platforms, resolve ceilings if needed
            if carry.y > 0.0 {
                new_pos.y += carry.y;
                // If we now intersect a ceiling, push back down
                let mut pushed_down = false;
                for p in &self.platforms {
                    if aabb_overlap(new_pos, self.player.size, p.pos, p.size) {
                        let (_, _, px_b, _) = rect_edges(p.pos, p.size);
                        let (_, _, _, pl_t2) = rect_edges(new_pos, self.player.size);
                        new_pos.y = px_b - (pl_t2 - new_pos.y);
                        pushed_down = true;
                    }
                }
                for (j, mp) in self.moving_platforms.iter().enumerate() {
                    if Some(j) == self.support_mover { continue; }
                    if aabb_overlap(new_pos, self.player.size, mp.pos, mp.size) {
                        let (_, _, px_b, _) = rect_edges(mp.pos, mp.size);
                        let (_, _, _, pl_t2) = rect_edges(new_pos, self.player.size);
                        new_pos.y = px_b - (pl_t2 - new_pos.y);
                        pushed_down = true;
                    }
                }
                if pushed_down {
                    self.vel.y = 0.0;
                }
            }
        }

        // Commit position
        self.player.pos = new_pos;

        // Update camera to follow player horizontally with smoothing and clamping + dead zone
        let half_w = 960.0 * 0.5; // default camera width/2
        let mut desired = self.camera_pos.x;
        let min_x = self.level_min_x + half_w;
        let max_x = self.level_max_x - half_w;
        if self.player.pos.x > self.camera_pos.x + self.cam_deadzone_half {
            desired = (self.player.pos.x - self.cam_deadzone_half).clamp(min_x, max_x);
        } else if self.player.pos.x < self.camera_pos.x - self.cam_deadzone_half {
            desired = (self.player.pos.x + self.cam_deadzone_half).clamp(min_x, max_x);
        }
        let t = 1.0 - (-self.cam_follow_speed * dt).exp(); // exponential smoothing
        self.camera_pos.x += (desired - self.camera_pos.x) * t;
        self.camera_pos.y = 0.0; // keep horizon flat for now

        // Simple kill plane: respawn if you fall too low
        if self.player.pos.y < -1000.0 {
            self.reset_level();
        }

        // End flag: touch to restart level
        if aabb_overlap(self.player.pos, self.player.size, self.end_flag.pos, self.end_flag.size) {
            self.reset_level();
        }

        // Optional: shader/projection camera could be set here if engine exposed it
    }

    fn render(&mut self, e: &mut Engine) {
        let r = e.renderer();
        let cam = self.camera_pos;

        // Sky/background fixed to screen center (does not scroll)
        r.solid_quad(Vec2::new(0.0, 0.0), Vec2::new(960.0, 540.0), Color::from_rgba(30, 30, 45, 255));

        // Parallax background layers (far and mid hills)
        r.solid_quad(Vec2::new(-cam.x * 0.2, -200.0), Vec2::new(12000.0, 200.0), Color::from_rgba(20, 50, 80, 255));
        r.solid_quad(Vec2::new(-cam.x * 0.5, -220.0), Vec2::new(9000.0, 180.0), Color::from_rgba(35, 70, 110, 255));

        // Platforms (world -> screen by subtracting camera)
        for p in &self.platforms {
            r.solid_quad(p.pos - cam, p.size, p.color);
        }
        // Moving platforms
        for mp in &self.moving_platforms {
            r.solid_quad(mp.pos - cam, mp.size, mp.color);
        }
        // End flag
        r.solid_quad(self.end_flag.pos - cam, self.end_flag.size, self.end_flag.color);
        // Player
        r.solid_quad(self.player.pos - cam, self.player.size, self.player.color);
    }
}

// Helpers
fn approach(current: f32, target: f32, delta: f32) -> f32 {
    if current < target {
        (current + delta).min(target)
    } else {
        (current - delta).max(target)
    }
}

fn rect_edges(center: Vec2, size: Vec2) -> (f32, f32, f32, f32) {
    let hx = size.x * 0.5;
    let hy = size.y * 0.5;
    (center.x - hx, center.x + hx, center.y - hy, center.y + hy) // (l, r, b, t)
}

fn aabb_overlap(a_pos: Vec2, a_size: Vec2, b_pos: Vec2, b_size: Vec2) -> bool {
    let (al, ar, ab, at) = rect_edges(a_pos, a_size);
    let (bl, br, bb, bt) = rect_edges(b_pos, b_size);
    !(ar <= bl || al >= br || at <= bb || ab >= bt)
}

fn main() {
    // World setup with extended level width for side-scrolling
    let mut platforms = Vec::new();
    let mut moving_platforms = Vec::new();

    // Ground split into segments to create death gaps
    // Segment 1: [-400, 200]
    platforms.push(RectObj { pos: Vec2::new(-100.0, -250.0), size: Vec2::new(600.0, 60.0), color: Color::from_rgba(70, 120, 80, 255) });
    // Segment 2: [400, 1160]
    platforms.push(RectObj { pos: Vec2::new(780.0, -250.0), size: Vec2::new(760.0, 60.0), color: Color::from_rgba(70, 120, 80, 255) });
    // Segment 3: [1200, 1900]
    platforms.push(RectObj { pos: Vec2::new(1550.0, -250.0), size: Vec2::new(700.0, 60.0), color: Color::from_rgba(70, 120, 80, 255) });
    // Segment 4: [2200, 2800]
    platforms.push(RectObj { pos: Vec2::new(2500.0, -250.0), size: Vec2::new(600.0, 60.0), color: Color::from_rgba(70, 120, 80, 255) });
    // Segment 5: [3100, 3500]
    platforms.push(RectObj { pos: Vec2::new(3300.0, -250.0), size: Vec2::new(400.0, 60.0), color: Color::from_rgba(70, 120, 80, 255) });
    // Segment 6: [3600, 4000]
    platforms.push(RectObj { pos: Vec2::new(3800.0, -250.0), size: Vec2::new(400.0, 60.0), color: Color::from_rgba(70, 120, 80, 255) });
    // NEW ground segments for longer level
    // Segment 7: [4200, 5000]
    platforms.push(RectObj { pos: Vec2::new(4600.0, -250.0), size: Vec2::new(800.0, 60.0), color: Color::from_rgba(70, 120, 80, 255) });
    // Gap
    // Segment 8: [5200, 6100]
    platforms.push(RectObj { pos: Vec2::new(5650.0, -250.0), size: Vec2::new(900.0, 60.0), color: Color::from_rgba(70, 120, 80, 255) });

    // Original ledge steps (left area)
    platforms.push(RectObj { pos: Vec2::new(-300.0, -150.0), size: Vec2::new(160.0, 24.0), color: Color::from_rgba(90, 140, 100, 255) });
    platforms.push(RectObj { pos: Vec2::new(-40.0, -80.0), size: Vec2::new(160.0, 24.0), color: Color::from_rgba(90, 140, 100, 255) });
    platforms.push(RectObj { pos: Vec2::new(240.0, -20.0), size: Vec2::new(160.0, 24.0), color: Color::from_rgba(90, 140, 100, 255) });

    // Ceiling chunk near spawn
    platforms.push(RectObj { pos: Vec2::new(0.0, 180.0), size: Vec2::new(800.0, 20.0), color: Color::from_rgba(60, 100, 70, 255) });

    // Pipe-like obstacle
    platforms.push(RectObj { pos: Vec2::new(500.0, -190.0), size: Vec2::new(80.0, 120.0), color: Color::from_rgba(40, 160, 100, 255) });

    // Light jump puzzles and extra platforms
    platforms.push(RectObj { pos: Vec2::new(300.0, -140.0), size: Vec2::new(140.0, 24.0), color: Color::from_rgba(90, 140, 100, 255) }); // stepping stone over first gap
    platforms.push(RectObj { pos: Vec2::new(1200.0, -60.0), size: Vec2::new(200.0, 24.0), color: Color::from_rgba(90, 140, 100, 255) });
    platforms.push(RectObj { pos: Vec2::new(1500.0, 0.0), size: Vec2::new(200.0, 24.0), color: Color::from_rgba(90, 140, 100, 255) });
    platforms.push(RectObj { pos: Vec2::new(1800.0, 40.0), size: Vec2::new(260.0, 24.0), color: Color::from_rgba(90, 140, 100, 255) });
    platforms.push(RectObj { pos: Vec2::new(2100.0, -30.0), size: Vec2::new(160.0, 24.0), color: Color::from_rgba(120, 160, 110, 255) });

    // Extra jump puzzle in new section
    platforms.push(RectObj { pos: Vec2::new(4300.0, -120.0), size: Vec2::new(140.0, 24.0), color: Color::from_rgba(90, 140, 100, 255) });
    platforms.push(RectObj { pos: Vec2::new(5000.0, -20.0), size: Vec2::new(160.0, 24.0), color: Color::from_rgba(90, 140, 100, 255) });
    platforms.push(RectObj { pos: Vec2::new(5400.0, 20.0), size: Vec2::new(200.0, 24.0), color: Color::from_rgba(120, 160, 110, 255) });

    // Moving platforms
    moving_platforms.push(MovingPlatform {
        base: Vec2::new(800.0, -130.0), // moved right by 100 units
        size: Vec2::new(140.0, 24.0),
        color: Color::from_rgba(120, 180, 200, 255),
        axis: Axis::Horizontal,
        amplitude: 120.0,
        speed: 0.8,
        phase: -std::f32::consts::FRAC_PI_2, // start at leftmost
        pos: Vec2::new(800.0 - 120.0, -130.0),
        prev_pos: Vec2::new(800.0 - 120.0, -130.0),
    });
    moving_platforms.push(MovingPlatform {
        base: Vec2::new(2400.0, -150.0),
        size: Vec2::new(180.0, 24.0), // widened for more forgiving footing on ascent
        color: Color::from_rgba(120, 180, 200, 255),
        axis: Axis::Vertical,
        amplitude: 120.0,
        speed: 1.2,
        phase: std::f32::consts::FRAC_PI_2, // start at topmost
        pos: Vec2::new(2400.0, -150.0 + 120.0),
        prev_pos: Vec2::new(2400.0, -150.0 + 120.0),
    });
    moving_platforms.push(MovingPlatform {
        base: Vec2::new(2950.0, -80.0),
        size: Vec2::new(180.0, 24.0),
        color: Color::from_rgba(120, 180, 200, 255),
        axis: Axis::Horizontal,
        amplitude: 200.0,
        speed: 0.9,
        phase: -std::f32::consts::FRAC_PI_2, // start at leftmost
        pos: Vec2::new(2950.0 - 200.0, -80.0),
        prev_pos: Vec2::new(2950.0 - 200.0, -80.0),
    });

    // New movers
    moving_platforms.push(MovingPlatform {
        base: Vec2::new(4000.0, -70.0),
        size: Vec2::new(140.0, 24.0),
        color: Color::from_rgba(120, 180, 200, 255),
        axis: Axis::Horizontal,
        amplitude: 180.0,
        speed: 1.1,
        phase: -std::f32::consts::FRAC_PI_2, // start at leftmost
        pos: Vec2::new(4000.0 - 180.0, -70.0),
        prev_pos: Vec2::new(4000.0 - 180.0, -70.0),
    });
    moving_platforms.push(MovingPlatform {
        base: Vec2::new(4900.0, -180.0),
        size: Vec2::new(160.0, 24.0),
        color: Color::from_rgba(120, 180, 200, 255),
        axis: Axis::Vertical,
        amplitude: 140.0,
        speed: 0.8,
        phase: std::f32::consts::FRAC_PI_2, // start at topmost
        pos: Vec2::new(4900.0, -180.0 + 140.0),
        prev_pos: Vec2::new(4900.0, -180.0 + 140.0),
    });
    moving_platforms.push(MovingPlatform {
        base: Vec2::new(5600.0, -60.0),
        size: Vec2::new(200.0, 24.0),
        color: Color::from_rgba(120, 180, 200, 255),
        axis: Axis::Horizontal,
        amplitude: 220.0,
        speed: 1.0,
        phase: -std::f32::consts::FRAC_PI_2, // start at leftmost
        pos: Vec2::new(5600.0 - 220.0, -60.0),
        prev_pos: Vec2::new(5600.0 - 220.0, -60.0),
    });

    let player_start = Vec2::new(-380.0, -200.0);

    let game = MarioGame {
        player: RectObj {
            pos: player_start,
            size: Vec2::new(24.0, 34.0),
            color: Color::from_rgba(230, 60, 60, 255),
        },
        vel: Vec2::new(0.0, 0.0),
        on_ground: false,
        platforms,
        moving_platforms,
        end_flag: RectObj { pos: Vec2::new(6000.0, -190.0), size: Vec2::new(24.0, 120.0), color: Color::from_rgba(250, 220, 70, 255) },
        spawn_point: player_start,
        // camera/level
        camera_pos: Vec2::new(player_start.x, 0.0),
        level_min_x: -800.0,
        level_max_x: 6200.0,
        cam_follow_speed: 6.0,
        // tuning
        gravity: -1800.0,
        move_speed: 220.0,
        sprint_mult: 1.6,
        jump_vel: 720.0,
        accel_ground: 2800.0,
        accel_air: 1600.0,
        drag_ground: 3000.0,
        jump_cut_mult: 0.5,
        cam_deadzone_half: 80.0,
        mover_time: 0.0,
        support_mover: None,
    };

    run(game);
}
