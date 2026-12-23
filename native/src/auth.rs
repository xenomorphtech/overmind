//! Password login and signed session cookies compatible with legacy `ui_auth.json`.
use super::*;
use sha2::{Digest, Sha256};
use std::{collections::HashMap, path::Path, sync::Mutex};

pub const COOKIE: &str = "overmind_session";
pub const SESSION_SECONDS: i64 = 7 * 24 * 3600;
const MAX_FAILURES: usize = 5;
const WINDOW: i64 = 600;

pub const LOGIN_PAGE: &str = r#"<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Overmind · sign in</title>
<style>
:root { --bg:#f5f5f2; --surface:#fff; --ink:#1b1c1e; --muted:#666a71; --line:#d9d9d3; --accent:#2f55d4; --bad:#b0342c; }
@media (prefers-color-scheme: dark) { :root { --bg:#121315; --surface:#1b1d20; --ink:#e7e7e4; --muted:#9a9ea6; --line:#32353a; --accent:#8aa2ff; --bad:#f08880; } }
body { margin:0; min-height:100vh; display:grid; place-items:center; background:var(--bg); color:var(--ink);
  font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }
form { background:var(--surface); border:1px solid var(--line); border-radius:10px; padding:26px; width:min(340px,90vw); }
h1 { font-size:18px; margin:0 0 16px; } label { display:block; font-weight:600; font-size:13px; margin-bottom:4px; }
input { width:100%; box-sizing:border-box; font:inherit; color:inherit; background:var(--surface);
  border:1px solid var(--line); border-radius:6px; padding:8px 10px; }
button { margin-top:14px; width:100%; font:inherit; font-weight:600; padding:8px; border-radius:6px; cursor:pointer;
  border:1px solid var(--accent); background:var(--accent); color:var(--surface); }
:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
p { color:var(--bad); min-height:1.3em; margin:10px 0 0; font-size:13.5px; }
</style></head><body>
<form method="post" action="/login">
  <h1>Overmind</h1>
  <label for="p">Password</label>
  <input id="p" name="password" type="password" autocomplete="current-password" required autofocus>
  <button>Sign in</button>
  <p role="alert">__ERROR__</p>
</form></body></html>
"#;

pub struct UiAuth {
    salt: Vec<u8>,
    hash: Vec<u8>,
    secret: Vec<u8>,
    failures: Mutex<HashMap<String, Vec<i64>>>,
}

/// Stores a salted hash of a new dashboard password. Existing sessions end when the
/// server restarts.
pub fn set_password(dir: &Path, password: &str) -> Result<()> {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    ensure!(
        password.chars().count() >= 10,
        "password must be at least 10 characters"
    );
    ensure!(
        dir.join("server.config").try_exists()?,
        "not a state directory created by overmind init"
    );
    let (mut salt, mut secret) = ([0u8; 16], [0u8; 32]);
    for bytes in [&mut salt[..], &mut secret[..]] {
        getrandom::fill(bytes).map_err(|_| anyhow::anyhow!("random source unavailable"))?;
    }
    let hash = scrypt_n16384_r8_p1(password.as_bytes(), &salt);
    let body = json!({"salt":encode_hex(&salt),"hash":encode_hex(&hash),"secret":encode_hex(&secret)});
    let temporary = dir.join(".ui_auth.new");
    let _ = fs::remove_file(&temporary);
    fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(&temporary)?
        .write_all(body.to_string().as_bytes())?;
    fs::rename(temporary, dir.join("ui_auth.json"))?;
    Ok(())
}

impl UiAuth {
    pub fn load(dir: &Path) -> Result<Option<Self>> {
        let path = dir.join("ui_auth.json");
        if !path.try_exists()? {
            return Ok(None);
        }
        let v: V = serde_json::from_slice(&fs::read(&path)?)?;
        let salt = decode_hex(v["salt"].as_str().context("missing ui_auth salt")?)?;
        let hash = decode_hex(v["hash"].as_str().context("missing ui_auth hash")?)?;
        let secret = decode_hex(v["secret"].as_str().context("missing ui_auth secret")?)?;
        Ok(Some(Self {
            salt,
            hash,
            secret,
            failures: Mutex::new(HashMap::new()),
        }))
    }

    fn sign(&self, expiry: &str) -> String {
        encode_hex(&hmac_sha256(&self.secret, expiry.as_bytes()))
    }

    pub fn valid(&self, cookie: Option<&str>) -> bool {
        let Some(raw) = cookie else { return false };
        let Some((expiry, sig)) = raw.split_once('.') else {
            return false;
        };
        let Ok(ts) = expiry.parse::<i64>() else {
            return false;
        };
        if ts <= now() {
            return false;
        }
        let expected = self.sign(expiry);
        ct_eq(sig.as_bytes(), expected.as_bytes())
    }

    pub fn login(
        &self,
        password: &str,
        operator_token: Option<&str>,
        client: &str,
    ) -> std::result::Result<Option<String>, String> {
        let t = now();
        {
            let mut map = self.failures.lock().unwrap();
            let recent = map.entry(client.to_owned()).or_default();
            recent.retain(|&ts| t - ts < WINDOW);
            if recent.len() >= MAX_FAILURES {
                let wait = (WINDOW - (t - recent[0])).max(1);
                return Err(format!("Too many failed attempts; try again in {wait}s."));
            }
        }
        let ok_token =
            operator_token.is_some_and(|tok| ct_eq(password.trim().as_bytes(), tok.as_bytes()));
        let ok_pw = ok_token
            || ct_eq(
                &scrypt_n16384_r8_p1(password.as_bytes(), &self.salt),
                &self.hash,
            );
        if !ok_pw {
            let mut map = self.failures.lock().unwrap();
            map.entry(client.to_owned()).or_default().push(t);
            if map.len() > 10_000 {
                map.clear();
            }
            return Ok(None);
        }
        let expiry = (t + SESSION_SECONDS).to_string();
        Ok(Some(format!("{expiry}.{}", self.sign(&expiry))))
    }
}

pub fn extract_cookie<'a>(header: &'a str, name: &str) -> Option<&'a str> {
    for part in header.split(';') {
        if let Some((k, v)) = part.trim().split_once('=')
            && k.trim() == name
        {
            return Some(v.trim());
        }
    }
    None
}

fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

fn decode_hex(s: &str) -> Result<Vec<u8>> {
    ensure!(s.len() % 2 == 0, "invalid hex length");
    let mut out = Vec::with_capacity(s.len() / 2);
    for pair in s.as_bytes().chunks_exact(2) {
        let hi = hex_nibble(pair[0])?;
        let lo = hex_nibble(pair[1])?;
        out.push((hi << 4) | lo);
    }
    Ok(out)
}

fn hex_nibble(b: u8) -> Result<u8> {
    match b {
        b'0'..=b'9' => Ok(b - b'0'),
        b'a'..=b'f' => Ok(b - b'a' + 10),
        b'A'..=b'F' => Ok(b - b'A' + 10),
        _ => bail!("invalid hex digit"),
    }
}

fn encode_hex(bytes: &[u8]) -> String {
    let mut s = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        use std::fmt::Write;
        let _ = write!(&mut s, "{b:02x}");
    }
    s
}

fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut k = [0u8; 64];
    if key.len() > 64 {
        let h = Sha256::digest(key);
        k[..32].copy_from_slice(&h);
    } else {
        k[..key.len()].copy_from_slice(key);
    }
    let mut ipad = [0x36u8; 64];
    let mut opad = [0x5cu8; 64];
    for i in 0..64 {
        ipad[i] ^= k[i];
        opad[i] ^= k[i];
    }
    let mut inner = Sha256::new();
    inner.update(ipad);
    inner.update(msg);
    let inner_hash = inner.finalize();

    let mut outer = Sha256::new();
    outer.update(opad);
    outer.update(inner_hash);
    outer.finalize().into()
}

fn pbkdf2_hmac_sha256_iter1(password: &[u8], salt: &[u8], out: &mut [u8]) {
    let mut block_idx = 1u32;
    for chunk in out.chunks_mut(32) {
        let mut msg = Vec::with_capacity(salt.len() + 4);
        msg.extend_from_slice(salt);
        msg.extend_from_slice(&block_idx.to_be_bytes());
        let u = hmac_sha256(password, &msg);
        chunk.copy_from_slice(&u[..chunk.len()]);
        block_idx += 1;
    }
}

fn salsa20_8(b: &mut [u32; 16]) {
    let mut x = *b;
    for _ in 0..4 {
        x[4] ^= x[0].wrapping_add(x[12]).rotate_left(7);
        x[8] ^= x[4].wrapping_add(x[0]).rotate_left(9);
        x[12] ^= x[8].wrapping_add(x[4]).rotate_left(13);
        x[0] ^= x[12].wrapping_add(x[8]).rotate_left(18);
        x[9] ^= x[5].wrapping_add(x[1]).rotate_left(7);
        x[13] ^= x[9].wrapping_add(x[5]).rotate_left(9);
        x[1] ^= x[13].wrapping_add(x[9]).rotate_left(13);
        x[5] ^= x[1].wrapping_add(x[13]).rotate_left(18);
        x[14] ^= x[10].wrapping_add(x[6]).rotate_left(7);
        x[2] ^= x[14].wrapping_add(x[10]).rotate_left(9);
        x[6] ^= x[2].wrapping_add(x[14]).rotate_left(13);
        x[10] ^= x[6].wrapping_add(x[2]).rotate_left(18);
        x[3] ^= x[15].wrapping_add(x[11]).rotate_left(7);
        x[7] ^= x[3].wrapping_add(x[15]).rotate_left(9);
        x[11] ^= x[7].wrapping_add(x[3]).rotate_left(13);
        x[15] ^= x[11].wrapping_add(x[7]).rotate_left(18);

        x[1] ^= x[0].wrapping_add(x[3]).rotate_left(7);
        x[2] ^= x[1].wrapping_add(x[0]).rotate_left(9);
        x[3] ^= x[2].wrapping_add(x[1]).rotate_left(13);
        x[0] ^= x[3].wrapping_add(x[2]).rotate_left(18);
        x[6] ^= x[5].wrapping_add(x[4]).rotate_left(7);
        x[7] ^= x[6].wrapping_add(x[5]).rotate_left(9);
        x[4] ^= x[7].wrapping_add(x[6]).rotate_left(13);
        x[5] ^= x[4].wrapping_add(x[7]).rotate_left(18);
        x[11] ^= x[10].wrapping_add(x[9]).rotate_left(7);
        x[8] ^= x[11].wrapping_add(x[10]).rotate_left(9);
        x[9] ^= x[8].wrapping_add(x[11]).rotate_left(13);
        x[10] ^= x[9].wrapping_add(x[8]).rotate_left(18);
        x[12] ^= x[15].wrapping_add(x[14]).rotate_left(7);
        x[13] ^= x[12].wrapping_add(x[15]).rotate_left(9);
        x[14] ^= x[13].wrapping_add(x[12]).rotate_left(13);
        x[15] ^= x[14].wrapping_add(x[13]).rotate_left(18);
    }
    for i in 0..16 {
        b[i] = b[i].wrapping_add(x[i]);
    }
}

fn block_mix_r8(b: &mut [u32; 256], y: &mut [u32; 256]) {
    let mut x = [0u32; 16];
    x.copy_from_slice(&b[240..256]);
    for i in 0..16 {
        let src = &b[i * 16..(i + 1) * 16];
        for j in 0..16 {
            x[j] ^= src[j];
        }
        salsa20_8(&mut x);
        let dst_block = if i % 2 == 0 { i / 2 } else { 8 + i / 2 };
        y[dst_block * 16..(dst_block + 1) * 16].copy_from_slice(&x);
    }
    b.copy_from_slice(y);
}

/// RFC 7914 scrypt with N=16384, r=8, p=1, dkLen=32 (matching Python overmind/auth.py).
pub fn scrypt_n16384_r8_p1(password: &[u8], salt: &[u8]) -> [u8; 32] {
    const N: usize = 16384;
    let mut buf = [0u8; 1024];
    pbkdf2_hmac_sha256_iter1(password, salt, &mut buf);

    let mut x = [0u32; 256];
    for (i, chunk) in buf.chunks_exact(4).enumerate() {
        x[i] = u32::from_le_bytes(chunk.try_into().unwrap());
    }
    let mut y = [0u32; 256];
    let mut v = vec![0u32; N * 256];
    for i in 0..N {
        v[i * 256..(i + 1) * 256].copy_from_slice(&x);
        block_mix_r8(&mut x, &mut y);
    }
    for _ in 0..N {
        let j = (x[240] as usize) & (N - 1);
        let vj = &v[j * 256..(j + 1) * 256];
        for k in 0..256 {
            x[k] ^= vj[k];
        }
        block_mix_r8(&mut x, &mut y);
    }
    for (i, word) in x.iter().enumerate() {
        buf[i * 4..(i + 1) * 4].copy_from_slice(&word.to_le_bytes());
    }
    let mut out = [0u8; 32];
    pbkdf2_hmac_sha256_iter1(password, &buf, &mut out);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scrypt_matches_python_vector() {
        // hashlib.scrypt(b"correct-horse-battery", salt=bytes.fromhex("00112233445566778899aabbccddeeff"), n=2**14, r=8, p=1, dklen=32).hex()
        let salt = decode_hex("00112233445566778899aabbccddeeff").unwrap();
        let got = encode_hex(&scrypt_n16384_r8_p1(b"correct-horse-battery", &salt));
        assert_eq!(
            got,
            "af0a1de7edb4abd51326fa23b423c6df23ed3c0d6af06e1fcc73cba836741e74"
        );
    }

    #[test]
    fn hmac_matches_rfc_vector() {
        let got = encode_hex(&hmac_sha256(
            b"key",
            b"The quick brown fox jumps over the lazy dog",
        ));
        assert_eq!(
            got,
            "f7bc83f430538424b13298e6aa6fb143ef4d59a14946175997479dbc2d1a3cd8"
        );
    }
}
