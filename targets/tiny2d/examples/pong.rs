use tiny2d::prelude::*;

struct Pong {
    ball: Ball,
    paddle_l: RectObj,
    paddle_r: RectObj,
    speed: f32,
}

struct Ball {
    pos: Vec2,
    vel: Vec2,
    size: Vec2,
    color: Color,
}
struct RectObj {
    pos: Vec2,
    size: Vec2,
    color: Color,
}

impl Game for Pong {
    fn init(&mut self, e: &mut Engine) {
        // nothing needed yet; camera auto-configured by engine
        let _ = e; // silence warning
    }

    fn update(&mut self, e: &mut Engine) {
        let dt = e.time().dt.max(0.0);

        // Input for paddles
        let up_l = e.input().key_down(KeyCode::W);
        let down_l = e.input().key_down(KeyCode::S);
        let up_r = e.input().key_down(KeyCode::Up);
        let down_r = e.input().key_down(KeyCode::Down);

        let move_amt = self.speed * dt;
        if up_l {
            self.paddle_l.pos.y += move_amt;
        }
        if down_l {
            self.paddle_l.pos.y -= move_amt;
        }
        if up_r {
            self.paddle_r.pos.y += move_amt;
        }
        if down_r {
            self.paddle_r.pos.y -= move_amt;
        }

        // Ball movement
        self.ball.pos += self.ball.vel * dt;

        // Simple bounds (assume 960x540 default; camera centered)
        let half_w = 960.0 * 0.5;
        let half_h = 540.0 * 0.5;

        // Top/bottom bounce
        if self.ball.pos.y + self.ball.size.y * 0.5 > half_h {
            self.ball.pos.y = half_h - self.ball.size.y * 0.5;
            self.ball.vel.y = -self.ball.vel.y;
        }
        if self.ball.pos.y - self.ball.size.y * 0.5 < -half_h {
            self.ball.pos.y = -half_h + self.ball.size.y * 0.5;
            self.ball.vel.y = -self.ball.vel.y;
        }

        // Paddle collisions
        if aabb_overlap(
            self.ball.pos,
            self.ball.size,
            self.paddle_l.pos,
            self.paddle_l.size,
        ) && self.ball.vel.x < 0.0
        {
            self.ball.pos.x =
                self.paddle_l.pos.x + self.paddle_l.size.x * 0.5 + self.ball.size.x * 0.5;
            self.ball.vel.x = -self.ball.vel.x;
        }
        if aabb_overlap(
            self.ball.pos,
            self.ball.size,
            self.paddle_r.pos,
            self.paddle_r.size,
        ) && self.ball.vel.x > 0.0
        {
            self.ball.pos.x =
                self.paddle_r.pos.x - self.paddle_r.size.x * 0.5 - self.ball.size.x * 0.5;
            self.ball.vel.x = -self.ball.vel.x;
        }

        // Left/right reset
        if self.ball.pos.x.abs() > half_w + 50.0 {
            self.ball.pos = Vec2::new(0.0, 0.0);
            self.ball.vel = Vec2::new(self.ball.vel.x.signum() * -260.0, 160.0);
        }
    }

    fn render(&mut self, e: &mut Engine) {
        let r = e.renderer();

        r.solid_quad(self.ball.pos, self.ball.size, self.ball.color);
        r.solid_quad(self.paddle_l.pos, self.paddle_l.size, self.paddle_l.color);
        r.solid_quad(self.paddle_r.pos, self.paddle_r.size, self.paddle_r.color);
    }
}

fn aabb_overlap(a_pos: Vec2, a_size: Vec2, b_pos: Vec2, b_size: Vec2) -> bool {
    let a_half = a_size * 0.5;
    let b_half = b_size * 0.5;
    let dx = (a_pos.x - b_pos.x).abs();
    let dy = (a_pos.y - b_pos.y).abs();
    dx < (a_half.x + b_half.x) && dy < (a_half.y + b_half.y)
}

fn main() {
    let game = Pong {
        ball: Ball {
            pos: Vec2::new(0.0, 0.0),
            vel: Vec2::new(260.0, 160.0),
            size: Vec2::new(18.0, 18.0),
            color: Color::from_rgba(230, 230, 255, 255),
        },
        paddle_l: RectObj {
            pos: Vec2::new(-420.0, 0.0),
            size: Vec2::new(16.0, 120.0),
            color: Color::from_rgba(180, 220, 255, 255),
        },
        paddle_r: RectObj {
            pos: Vec2::new(420.0, 0.0),
            size: Vec2::new(16.0, 120.0),
            color: Color::from_rgba(255, 180, 180, 255),
        },
        speed: 420.0,
    };

    run(game);
}
