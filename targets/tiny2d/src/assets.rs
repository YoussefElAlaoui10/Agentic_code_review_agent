use miniquad as mq;

#[derive(Clone)]
pub struct Texture {
    #[allow(dead_code)]
    pub(crate) id: mq::Texture,
    pub width: u32,
    pub height: u32,
}
