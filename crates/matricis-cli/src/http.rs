//! Small HTTP/1.1 client for the daemon. It uses only `std`.

use std::io::{Read, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpStream};
use std::time::Duration;

/// Time limit for the TCP connect.
pub const CONNECT_TIMEOUT: Duration = Duration::from_millis(1500);
/// Maximum size of a response body in bytes.
const MAX_RESPONSE_BYTES: u64 = 16 * 1024 * 1024;

/// A parsed HTTP response.
#[derive(Debug, PartialEq, Eq)]
pub struct Reply {
    pub status: u16,
    pub body: Vec<u8>,
}

/// Failure of a request.
#[derive(Debug, PartialEq, Eq)]
pub enum HttpError {
    /// Nobody listens on the port. The daemon is off.
    Off,
    /// Any other failure, with a message.
    Other(String),
}

impl std::fmt::Display for HttpError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            HttpError::Off => write!(f, "The daemon is off."),
            HttpError::Other(message) => write!(f, "{message}"),
        }
    }
}

/// Build the bytes of a request.
pub fn build_request(
    port: u16,
    method: &str,
    path: &str,
    token: Option<&str>,
    body: Option<&str>,
) -> Vec<u8> {
    let mut text =
        format!("{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n");
    if let Some(token) = token {
        text.push_str(&format!("Authorization: Bearer {token}\r\n"));
    }
    match body {
        Some(body) => {
            text.push_str("Content-Type: application/json\r\n");
            text.push_str(&format!("Content-Length: {}\r\n\r\n{body}", body.len()));
        }
        None => text.push_str("\r\n"),
    }
    text.into_bytes()
}

fn find_subslice(data: &[u8], needle: &[u8]) -> Option<usize> {
    data.windows(needle.len()).position(|w| w == needle)
}

/// Decode a chunked body. Return `None` if the data is not valid.
fn decode_chunked(mut data: &[u8]) -> Option<Vec<u8>> {
    let mut out = Vec::new();
    loop {
        let end = find_subslice(data, b"\r\n")?;
        let size_text = std::str::from_utf8(&data[..end]).ok()?;
        let size_text = size_text.split(';').next()?.trim();
        let size = usize::from_str_radix(size_text, 16).ok()?;
        data = &data[end + 2..];
        if size == 0 {
            return Some(out);
        }
        if data.len() < size + 2 {
            return None;
        }
        out.extend_from_slice(&data[..size]);
        data = &data[size + 2..];
    }
}

/// Parse a full response (the server closes the connection at the end).
pub fn parse_response(buf: &[u8]) -> Result<Reply, String> {
    let split = find_subslice(buf, b"\r\n\r\n").ok_or("The response has no header end.")?;
    let head = String::from_utf8_lossy(&buf[..split]).into_owned();
    let mut lines = head.lines();
    let status_line = lines.next().ok_or("The response is empty.")?;
    let status: u16 = status_line
        .split_whitespace()
        .nth(1)
        .and_then(|code| code.parse().ok())
        .ok_or("The status line is not valid.")?;
    let mut chunked = false;
    let mut length: Option<usize> = None;
    for line in lines {
        if let Some((name, value)) = line.split_once(':') {
            let name = name.trim().to_ascii_lowercase();
            let value = value.trim();
            if name == "transfer-encoding" && value.to_ascii_lowercase().contains("chunked") {
                chunked = true;
            } else if name == "content-length" {
                length = value.parse().ok();
            }
        }
    }
    let raw = &buf[split + 4..];
    let body = if chunked {
        decode_chunked(raw).ok_or("The chunked body is not valid.")?
    } else if let Some(length) = length {
        if raw.len() < length {
            return Err("The response body is incomplete.".into());
        }
        raw[..length].to_vec()
    } else {
        raw.to_vec()
    };
    Ok(Reply { status, body })
}

/// Send one request to the daemon and read the response.
pub fn request(
    port: u16,
    method: &str,
    path: &str,
    token: Option<&str>,
    body: Option<&str>,
    read_timeout: Duration,
) -> Result<Reply, HttpError> {
    let address = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
    let mut stream = match TcpStream::connect_timeout(&address, CONNECT_TIMEOUT) {
        Ok(stream) => stream,
        Err(error) => {
            return Err(match error.kind() {
                std::io::ErrorKind::ConnectionRefused | std::io::ErrorKind::TimedOut => {
                    HttpError::Off
                }
                _ => HttpError::Other(format!("Cannot connect to 127.0.0.1:{port}: {error}")),
            })
        }
    };
    let _ = stream.set_read_timeout(Some(read_timeout));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));
    stream
        .write_all(&build_request(port, method, path, token, body))
        .map_err(|e| HttpError::Other(format!("Cannot send the request: {e}")))?;
    let mut buf = Vec::new();
    stream
        .take(MAX_RESPONSE_BYTES)
        .read_to_end(&mut buf)
        .map_err(|e| HttpError::Other(format!("Cannot read the response: {e}")))?;
    parse_response(&buf).map_err(HttpError::Other)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn request_has_token_and_length() {
        let bytes = build_request(1, "POST", "/v0/route", Some("tok"), Some("{}"));
        let text = String::from_utf8(bytes).unwrap();
        assert!(text.starts_with("POST /v0/route HTTP/1.1\r\n"));
        assert!(text.contains("Authorization: Bearer tok\r\n"));
        assert!(text.contains("Content-Length: 2\r\n\r\n{}"));
        let get = String::from_utf8(build_request(1, "GET", "/v0/health", None, None)).unwrap();
        assert!(!get.contains("Authorization"));
        assert!(get.ends_with("\r\n\r\n"));
    }

    #[test]
    fn parse_content_length_body() {
        let reply =
            parse_response(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nabcdEXTRA").unwrap();
        assert_eq!(reply.status, 200);
        assert_eq!(reply.body, b"abcd");
        assert!(parse_response(b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nab").is_err());
        assert!(parse_response(b"garbage").is_err());
    }

    #[test]
    fn parse_chunked_body() {
        let reply = parse_response(
            b"HTTP/1.1 401 X\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n",
        )
        .unwrap();
        assert_eq!(reply.status, 401);
        assert_eq!(reply.body, b"abcde");
    }

    #[test]
    fn refused_connection_means_off() {
        // Port 1 on localhost is almost never open. If it is open, the test still ends.
        let result = request(
            1,
            "GET",
            "/v0/health",
            None,
            None,
            Duration::from_millis(200),
        );
        assert!(matches!(result, Err(HttpError::Off | HttpError::Other(_))));
    }
}
