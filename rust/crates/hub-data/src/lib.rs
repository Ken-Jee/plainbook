
mod generated;

pub use generated::*;
use serde::{Deserialize, Deserializer, Serialize, Serializer};

pub type Map<V> = indexmap::IndexMap<String, V>;

#[derive(Debug, Clone, PartialEq, Default)]
pub enum Absent<T> {
    #[default]
    Missing,
    Present(T),
}

impl<T> Absent<T> {
    pub fn absent(&self) -> bool {
        matches!(self, Absent::Missing)
    }
}

impl<T: Serialize> Serialize for Absent<T> {
    fn serialize<S: Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
        match self {
            Absent::Present(v) => v.serialize(s),
            Absent::Missing => s.serialize_unit(),
        }
    }
}

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Absent<T> {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        T::deserialize(d).map(Absent::Present)
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn the_captured_sample_round_trips_byte_for_byte() {
        let raw = include_str!("../../../contracts/rebuild/sample.json");
        let v: serde_json::Value = serde_json::from_str(raw).unwrap();
        let typed: super::HubData = serde_json::from_value(v.clone()).unwrap();
        assert_eq!(serde_json::to_value(&typed).unwrap(), v);
        assert_eq!(serde_json::to_string(&typed).unwrap(), serde_json::to_string(&v).unwrap());
    }
}
