use std::io::{self, BufReader, Read};
use std::time::Instant;
use tinyasr::{Models, Transcription};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args_os().collect();
    let started = Instant::now();
    let input = std::fs::File::open(&args[3])?;
    let duration = input.metadata()?.len() as f64 / 32_000.0;
    let models = Models::load_file(&args[1], &args[2])?;
    let mut transcription = Transcription::new(&models, "ru", 4)?;
    let mut reader = BufReader::new(input);
    let mut output = String::new();
    let mut buffer = [0_u8; 32_000];
    let mut samples = Vec::with_capacity(16_000);
    let mut append = |words: Vec<tinyasr::Word>| {
        for word in words {
            if !output.is_empty() && !word.join {
                output.push(' ');
            }
            output.push_str(&word.text);
        }
    };
    loop {
        let mut count = 0;
        while count < buffer.len() {
            let got = reader.read(&mut buffer[count..])?;
            if got == 0 {
                break;
            }
            count += got;
        }
        if count == 0 {
            break;
        }
        if count % 2 != 0 {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "partial s16 sample").into());
        }
        samples.clear();
        samples.extend(buffer[..count].chunks_exact(2).map(|sample| {
            f32::from(i16::from_le_bytes([sample[0], sample[1]])) / 32768.0
        }));
        transcription.push(&samples);
        for words in transcription.by_ref() {
            append(words);
        }
    }
    transcription.finish();
    for words in transcription {
        append(words);
    }
    println!(
        r#"{{"text":"{}","duration_s":{duration:.1},"took_s":{:.1}}}"#,
        json_string_contents(&output),
        started.elapsed().as_secs_f64(),
    );
    Ok(())
}

fn json_string_contents(text: &str) -> String {
    use std::fmt::Write;
    let mut escaped = String::new();
    for ch in text.chars() {
        match ch {
            '"' => escaped.push_str("\\\""),
            '\\' => escaped.push_str("\\\\"),
            '\u{0000}'..='\u{001f}' => write!(escaped, "\\u{:04x}", ch as u32).unwrap(),
            _ => escaped.push(ch),
        }
    }
    escaped
}
