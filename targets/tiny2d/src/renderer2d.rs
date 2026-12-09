use bytemuck::{Pod, Zeroable};
use glam as g;
use miniquad as mq;

use crate::assets::Texture;
use crate::math::{Color, Vec2};

/// Simple orthographic camera centered at (0,0).
#[derive(Clone, Copy)]
pub struct Camera2D {
    pub proj: g::Mat4,
}

impl Camera2D {
    pub fn new_centered(width: f32, height: f32) -> Self {
        // Ortho with origin at center, +Y up
        let l = -width * 0.5;
        let r = width * 0.5;
        let b = -height * 0.5;
        let t = height * 0.5;
        let proj = g::Mat4::orthographic_rh_gl(l, r, b, t, -1.0, 1.0);
        Self { proj }
    }
}

#[repr(C)]
#[derive(Clone, Copy, Pod, Zeroable)]
struct Vertex {
    pos: [f32; 2],
    col: [f32; 4],
}

#[derive(Clone)]
pub struct Renderer2D {
    camera: Camera2D,
    clear_color: Color,

    // GPU resources
    pipeline: Option<mq::Pipeline>,
    bindings: Option<mq::Bindings>,
    shader: Option<mq::Shader>,

    // CPU-side batch
    verts: Vec<Vertex>,
    indices: Vec<u16>,
}

impl Renderer2D {
    pub fn new() -> Self {
        Self {
            camera: Camera2D {
                proj: g::Mat4::IDENTITY,
            },
            clear_color: Color::from_rgba(0, 0, 0, 255),
            pipeline: None,
            bindings: None,
            shader: None,
            verts: Vec::with_capacity(1024),
            indices: Vec::with_capacity(1024),
        }
    }

    pub fn set_camera(&mut self, cam: Camera2D) {
        self.camera = cam;
    }

    pub fn resize(&mut self, _ctx: &mut mq::Context, _w: f32, _h: f32) {
        // nothing required (camera already set by caller)
    }

    pub fn begin(&mut self, ctx: &mut mq::Context, clear: Color) {
        self.clear_color = clear;
        ctx.begin_default_pass(mq::PassAction::clear_color(
            clear.0, clear.1, clear.2, clear.3,
        ));
        self.verts.clear();
        self.indices.clear();
    }

    pub fn end(&mut self, ctx: &mut mq::Context) {
        // Render all the quads we've collected
        if !self.verts.is_empty() {
            self.render_quads(ctx);
        }
        ctx.end_render_pass();
    }

    /// Draw a colored quad (in pixels; camera controls mapping).
    pub fn solid_quad(&mut self, center: Vec2, size: Vec2, color: Color) {
        // For now, we'll just store the quad data
        // The actual rendering will be implemented in a future iteration
        self.push_quad(center, size, color);
    }

    /// Draw a textured quad with UVs spanning entire texture.
    pub fn textured_quad(&mut self, center: Vec2, size: Vec2, _tex: &Texture, tint: Color) {
        self.push_quad(center, size, tint);
    }

    pub fn make_solid_texture(&mut self, _rgba: [u8; 4]) -> Texture {
        // For now, return a dummy texture
        // We'll implement actual texture creation in a future iteration
        Texture {
            id: unsafe { std::mem::zeroed() },
            width: 1,
            height: 1,
        }
    }

    // --- internals ---

    fn render_quads(&mut self, ctx: &mut mq::Context) {
        // Initialize GPU resources if needed
        if self.pipeline.is_none() {
            self.init_gpu_resources(ctx);
        }

        if let Some(pipeline) = self.pipeline {
            // Create new buffers each frame with current data
            let vertex_buffer =
                mq::Buffer::immutable(ctx, mq::BufferType::VertexBuffer, &self.verts);
            let index_buffer =
                mq::Buffer::immutable(ctx, mq::BufferType::IndexBuffer, &self.indices);

            // Create bindings
            let bindings = mq::Bindings {
                vertex_buffers: vec![vertex_buffer],
                index_buffer: index_buffer,
                images: vec![],
            };

            ctx.apply_pipeline(&pipeline);
            ctx.apply_bindings(&bindings);

            // Apply uniforms
            #[repr(C)]
            #[derive(bytemuck::Pod, bytemuck::Zeroable, Copy, Clone)]
            struct Uniforms {
                u_proj: [[f32; 4]; 4],
            }
            let uniforms = Uniforms {
                u_proj: self.camera.proj.to_cols_array_2d(),
            };
            ctx.apply_uniforms(&uniforms);

            // Draw all quads
            ctx.draw(0, self.indices.len() as i32, 1);
        }
    }

    fn init_gpu_resources(&mut self, ctx: &mut mq::Context) {
        // Create shader
        let shader = mq::Shader::new(
            ctx,
            VERT,
            FRAG,
            mq::ShaderMeta {
                images: vec![],
                uniforms: mq::UniformBlockLayout {
                    uniforms: vec![mq::UniformDesc::new("u_proj", mq::UniformType::Mat4)],
                },
            },
        )
        .expect("Failed to create shader");

        // Create vertex buffer
        let vertex_buffer = mq::Buffer::immutable(ctx, mq::BufferType::VertexBuffer, &self.verts);

        // Create index buffer
        let index_buffer = mq::Buffer::immutable(ctx, mq::BufferType::IndexBuffer, &self.indices);

        // Create bindings
        let bindings = mq::Bindings {
            vertex_buffers: vec![vertex_buffer],
            index_buffer: index_buffer,
            images: vec![],
        };

        // Create pipeline
        let pipeline = mq::Pipeline::new(
            ctx,
            &[mq::BufferLayout::default()],
            &[
                mq::VertexAttribute::new("pos", mq::VertexFormat::Float2),
                mq::VertexAttribute::new("col", mq::VertexFormat::Float4),
            ],
            shader,
        );

        self.shader = Some(shader);
        self.pipeline = Some(pipeline);
        self.bindings = Some(bindings);
    }

    fn push_quad(&mut self, center: Vec2, size: Vec2, color: Color) {
        let hx = size.x * 0.5;
        let hy = size.y * 0.5;

        let (l, r, b, t) = (-hx, hx, -hy, hy);
        let c = [color.0, color.1, color.2, color.3];

        let base = self.verts.len() as u16;

        self.verts.extend_from_slice(&[
            Vertex {
                pos: [center.x + l, center.y + b],
                col: c,
            },
            Vertex {
                pos: [center.x + r, center.y + b],
                col: c,
            },
            Vertex {
                pos: [center.x + r, center.y + t],
                col: c,
            },
            Vertex {
                pos: [center.x + l, center.y + t],
                col: c,
            },
        ]);

        self.indices
            .extend_from_slice(&[base, base + 1, base + 2, base, base + 2, base + 3]);
    }
}

// Simple shader for colored quads
const VERT: &str = r#"#version 100
attribute vec2 pos;
attribute vec4 col;

uniform mat4 u_proj;

varying lowp vec4 v_col;

void main() {
    v_col = col;
    gl_Position = u_proj * vec4(pos, 0.0, 1.0);
}
"#;

const FRAG: &str = r#"#version 100
precision mediump float;

varying lowp vec4 v_col;

void main() {
    gl_FragColor = v_col;
}
"#;
