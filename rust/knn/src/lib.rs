//! The pure vote math of `src/foreman_inator/routing/knn.py` (the nearest-neighbour
//! start rule), ported to Rust. The Python module is the reference and still does the
//! routing; nothing calls this crate yet (#152).

use std::collections::BTreeMap;
use std::fmt;

/// The top tier: a vote moves no higher (`rules.TIERS` is 1, 2, 3).
pub const TOP_TIER: u8 = 3;

/// How many neighbours [`nearest`] takes unless the caller says otherwise.
pub const DEFAULT_K: usize = 10;

/// Why a function here refused its input.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    /// A vector holds NaN or infinity.
    NonFinite,
    /// Every value of a vector is zero, so it has no direction.
    AllZeros,
    /// A blob is not a whole number of float32 values.
    BadBlobLength,
    /// Two vectors differ in length.
    LengthMismatch,
    /// [`pick_tier`] or [`pick_tier_weighted`] was given no neighbours.
    NoNeighbours,
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Error::NonFinite => "embedding has a non-finite value",
            Error::AllZeros => "embedding is all zeros",
            Error::BadBlobLength => "bytes length not a multiple of item size",
            Error::LengthMismatch => "vectors differ in length",
            Error::NoNeighbours => "no neighbours to vote",
        })
    }
}

impl std::error::Error for Error {}

/// Unit length; [`Error::NonFinite`] for a NaN or infinite value, [`Error::AllZeros`]
/// for a zero vector.
pub fn normalise(vec: &[f64]) -> Result<Vec<f64>, Error> {
    let mut total = 0.0;
    for &x in vec {
        if !x.is_finite() {
            return Err(Error::NonFinite);
        }
        total += x * x;
    }
    let norm = total.sqrt();
    if norm == 0.0 {
        return Err(Error::AllZeros);
    }
    Ok(vec.iter().map(|&x| x / norm).collect())
}

/// Little-endian float32 bytes, 4 per value; a value too large for a float32 becomes
/// infinite, as in Python.
pub fn pack(vec: &[f64]) -> Vec<u8> {
    let mut out = Vec::with_capacity(vec.len() * 4);
    for &x in vec {
        out.extend_from_slice(&(x as f32).to_le_bytes());
    }
    out
}

/// The float32 values of a blob written by [`pack`]; [`Error::BadBlobLength`] when its
/// length is not a multiple of 4.
pub fn unpack(blob: &[u8]) -> Result<Vec<f32>, Error> {
    if !blob.len().is_multiple_of(4) {
        return Err(Error::BadBlobLength);
    }
    Ok(blob
        .chunks_exact(4)
        .map(|bytes| f32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]))
        .collect())
}

/// Dot product of two unit vectors; [`Error::LengthMismatch`] when the lengths differ.
pub fn cosine(a: &[f64], b: &[f64]) -> Result<f64, Error> {
    if a.len() != b.len() {
        return Err(Error::LengthMismatch);
    }
    Ok(a.iter().zip(b).map(|(&x, &y)| x * y).sum())
}

/// One accepted ticket [`nearest`] may learn from (a row of `load_pool`).
#[derive(Debug, Clone, PartialEq)]
pub struct PoolRow {
    pub ticket_id: i64,
    pub accepted_tier: u8,
    pub vector: Vec<f64>,
    /// The user kicked the ticket back on the accepted tier first.
    pub kicked_back: bool,
    /// The AI reviewer kicked the ticket back on the accepted tier.
    pub reviewer_kicked: bool,
}

impl PoolRow {
    /// A row accepted cleanly on `accepted_tier`: both kickback flags false.
    pub fn new(ticket_id: i64, accepted_tier: u8, vector: Vec<f64>) -> Self {
        Self {
            ticket_id,
            accepted_tier,
            vector,
            kicked_back: false,
            reviewer_kicked: false,
        }
    }
}

/// An accepted ticket similar to the new one, and what it votes for.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Neighbour {
    pub ticket_id: i64,
    pub similarity: f64,
    pub accepted_tier: u8,
    /// The user kicked the ticket back on the accepted tier first.
    pub kicked_back: bool,
    /// The AI reviewer kicked the ticket back on the accepted tier.
    pub reviewer_kicked: bool,
}

impl Neighbour {
    /// A neighbour accepted cleanly on `accepted_tier`: both kickback flags false.
    pub fn new(ticket_id: i64, similarity: f64, accepted_tier: u8) -> Self {
        Self {
            ticket_id,
            similarity,
            accepted_tier,
            kicked_back: false,
            reviewer_kicked: false,
        }
    }

    /// Step 4: the accepted tier, or one tier up when the user kicked it back there.
    pub fn vote_tier(&self) -> u8 {
        if self.kicked_back {
            self.accepted_tier.saturating_add(1).min(TOP_TIER)
        } else {
            self.accepted_tier
        }
    }

    /// Step 4: an AI reviewer kickback (and no user kickback) below the top tier.
    pub fn split(&self) -> bool {
        self.reviewer_kicked && !self.kicked_back && self.accepted_tier < TOP_TIER
    }

    /// Step 4: `(tier, weight)` pairs, weights summing to 1.
    pub fn votes(&self) -> Vec<(u8, f64)> {
        if self.split() {
            vec![(self.accepted_tier, 0.5), (self.accepted_tier + 1, 0.5)]
        } else {
            vec![(self.vote_tier(), 1.0)]
        }
    }
}

/// Step 3: the `k` most similar, highest similarity first, ties to the lower id.
pub fn nearest(query: &[f64], pool: &[PoolRow], k: usize) -> Result<Vec<Neighbour>, Error> {
    let mut scored = Vec::with_capacity(pool.len());
    for row in pool {
        scored.push(Neighbour {
            similarity: cosine(query, &row.vector)?,
            ticket_id: row.ticket_id,
            accepted_tier: row.accepted_tier,
            kicked_back: row.kicked_back,
            reviewer_kicked: row.reviewer_kicked,
        });
    }
    scored.sort_by(|a, b| {
        b.similarity
            .total_cmp(&a.similarity)
            .then_with(|| a.ticket_id.cmp(&b.ticket_id))
    });
    scored.truncate(k);
    Ok(scored)
}

/// Steps 4-5: `(tier, votes)`, the tier with the most votes; a tie goes to the cheapest
/// tied tier. [`Error::NoNeighbours`] for no neighbours.
pub fn pick_tier(neighbours: &[Neighbour]) -> Result<(u8, f64), Error> {
    if neighbours.is_empty() {
        return Err(Error::NoNeighbours);
    }
    let mut votes: BTreeMap<u8, f64> = BTreeMap::new();
    for n in neighbours {
        for (tier, weight) in n.votes() {
            *votes.entry(tier).or_insert(0.0) += weight;
        }
    }
    let mut best: Option<(u8, f64)> = None;
    for (&tier, &count) in &votes {
        let ahead = match best {
            Some((_, top)) => count > top,
            None => true,
        };
        if ahead {
            best = Some((tier, count));
        }
    }
    best.ok_or(Error::NoNeighbours)
}

/// Steps 4-5 with every vote scaled by the neighbour's `similarity`, so a close
/// neighbour counts for more than a distant one (a negative similarity counts as 0):
/// `(tier, weight)`, the tier with the highest total; a tie goes to the cheapest tied
/// tier. [`Error::NoNeighbours`] for no neighbours.
pub fn pick_tier_weighted(neighbours: &[Neighbour]) -> Result<(u8, f64), Error> {
    if neighbours.is_empty() {
        return Err(Error::NoNeighbours);
    }
    let mut votes: BTreeMap<u8, f64> = BTreeMap::new();
    for n in neighbours {
        let heft = n.similarity.max(0.0);
        for (tier, weight) in n.votes() {
            *votes.entry(tier).or_insert(0.0) += weight * heft;
        }
    }
    let mut best: Option<(u8, f64)> = None;
    for (&tier, &count) in &votes {
        let ahead = match best {
            Some((_, top)) => count > top,
            None => true,
        };
        if ahead {
            best = Some((tier, count));
        }
    }
    best.ok_or(Error::NoNeighbours)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn nb(tiers: &[u8]) -> Vec<Neighbour> {
        tiers
            .iter()
            .enumerate()
            .map(|(i, &t)| Neighbour::new(i as i64 + 1, 1.0 - i as f64 / 100.0, t))
            .collect()
    }

    fn ai(tiers: &[u8]) -> Vec<Neighbour> {
        tiers
            .iter()
            .enumerate()
            .map(|(i, &t)| Neighbour {
                reviewer_kicked: true,
                ..Neighbour::new(200 + i as i64, 0.5, t)
            })
            .collect()
    }

    fn kb(tiers: &[u8]) -> Vec<Neighbour> {
        tiers
            .iter()
            .enumerate()
            .map(|(i, &t)| Neighbour {
                kicked_back: true,
                ..Neighbour::new(100 + i as i64, 0.5, t)
            })
            .collect()
    }

    #[test]
    fn pick_tier_majority_and_cheapest_on_ties() {
        assert_eq!(
            pick_tier(&nb(&[1, 1, 1, 2, 2, 3, 3, 3, 3, 3])),
            Ok((3, 5.0))
        );
        assert_eq!(
            pick_tier(&nb(&[2, 2, 2, 1, 1, 1, 3, 3, 3, 3])),
            Ok((3, 4.0))
        );
        assert_eq!(pick_tier(&nb(&[3, 3, 1, 1, 2, 2])), Ok((1, 2.0)));
        assert_eq!(pick_tier(&nb(&[3, 3, 3, 2, 2, 2, 1])), Ok((2, 3.0)));
        assert_eq!(pick_tier(&nb(&[2])), Ok((2, 1.0)));
        assert_eq!(pick_tier(&[]), Err(Error::NoNeighbours));
    }

    #[test]
    fn nearest_orders_by_similarity_then_older_ticket() {
        let q = [1.0, 0.0];
        let pool = [
            PoolRow::new(5, 1, vec![0.0, 1.0]),
            PoolRow::new(9, 2, vec![1.0, 0.0]),
            PoolRow::new(3, 3, vec![1.0, 0.0]),
            PoolRow::new(4, 1, vec![0.6, 0.8]),
        ];
        let ids: Vec<i64> = nearest(&q, &pool, 3)
            .unwrap()
            .iter()
            .map(|n| n.ticket_id)
            .collect();
        assert_eq!(ids, [3, 9, 4]);
    }

    #[test]
    fn pick_tier_counts_half_votes() {
        assert_eq!(pick_tier(&ai(&[1; 10])), Ok((1, 5.0)));
        assert_eq!(pick_tier(&[ai(&[1; 9]), nb(&[2])].concat()), Ok((2, 5.5)));
        assert_eq!(pick_tier(&[ai(&[1; 9]), nb(&[1])].concat()), Ok((1, 5.5)));
        assert_eq!(
            pick_tier(&[ai(&[1, 1]), nb(&[1; 8])].concat()),
            Ok((1, 9.0))
        );
    }

    #[test]
    fn pick_tier_counts_a_kicked_back_neighbour_one_tier_up() {
        assert_eq!(
            pick_tier(&[nb(&[1, 1, 1, 1]), kb(&[1, 1, 1, 1, 1, 1])].concat()),
            Ok((2, 6.0))
        );
        assert_eq!(
            pick_tier(&[nb(&[1, 1, 1, 1, 1]), kb(&[1, 1, 1, 1, 1])].concat()),
            Ok((1, 5.0))
        );
        assert_eq!(
            pick_tier(&[nb(&[1, 1, 1, 1, 1, 1]), kb(&[1, 1, 1, 1])].concat()),
            Ok((1, 6.0))
        );
        assert_eq!(pick_tier(&kb(&[3, 3])), Ok((3, 2.0)));
        assert_eq!(Neighbour::new(1, 1.0, 2).vote_tier(), 2);
        assert_eq!(
            Neighbour {
                kicked_back: true,
                ..Neighbour::new(1, 1.0, 2)
            }
            .vote_tier(),
            3
        );
    }

    #[test]
    fn pick_tier_weighted_lets_one_close_neighbour_beat_three_distant_ones() {
        let found = [
            Neighbour::new(1, 1.0, 3),
            Neighbour::new(2, 0.25, 1),
            Neighbour::new(3, 0.25, 1),
            Neighbour::new(4, 0.25, 1),
        ];
        assert_eq!(pick_tier(&found), Ok((1, 3.0)));
        assert_eq!(pick_tier_weighted(&found), Ok((3, 1.0)));
    }

    #[test]
    fn pick_tier_weighted_gives_a_tie_to_the_cheapest_tier() {
        assert_eq!(
            pick_tier_weighted(&[Neighbour::new(1, 0.5, 2), Neighbour::new(2, 0.5, 1)]),
            Ok((1, 0.5))
        );
        let reviewer = Neighbour {
            reviewer_kicked: true,
            ..Neighbour::new(1, 1.0, 1)
        };
        assert_eq!(pick_tier_weighted(&[reviewer]), Ok((1, 0.5)));
        assert_eq!(
            pick_tier_weighted(&[reviewer, Neighbour::new(2, 0.25, 2)]),
            Ok((2, 0.75))
        );
        assert_eq!(
            pick_tier_weighted(&[Neighbour::new(1, 0.0, 3), Neighbour::new(2, -1.0, 2)]),
            Ok((2, 0.0))
        );
    }

    #[test]
    fn pick_tier_weighted_scales_a_kicked_back_neighbours_vote_one_tier_up() {
        let kicked = Neighbour {
            kicked_back: true,
            ..Neighbour::new(1, 0.75, 1)
        };
        assert_eq!(
            pick_tier_weighted(&[kicked, Neighbour::new(2, 0.5, 1)]),
            Ok((2, 0.75))
        );
    }

    #[test]
    fn pick_tier_weighted_counts_a_negative_similarity_as_zero() {
        assert_eq!(
            pick_tier_weighted(&[Neighbour::new(1, -0.5, 3), Neighbour::new(2, 0.25, 1)]),
            Ok((1, 0.25))
        );
    }

    #[test]
    fn pick_tier_weighted_needs_a_neighbour() {
        assert_eq!(pick_tier_weighted(&[]), Err(Error::NoNeighbours));
    }

    #[test]
    fn vector_roundtrip_is_unit_float32() {
        let v = normalise(&[3.0, 4.0]).unwrap();
        assert_eq!(v, [0.6, 0.8]);
        let blob = pack(&v);
        assert_eq!(blob.len(), 8);
        let rounded: Vec<f64> = unpack(&blob)
            .unwrap()
            .iter()
            .map(|x| (f64::from(*x) * 1e6).round() / 1e6)
            .collect();
        assert_eq!(rounded, [0.6, 0.8]);
        assert_eq!(normalise(&[0.0, 0.0]), Err(Error::AllZeros));
        assert_eq!(normalise(&[f64::NAN]), Err(Error::NonFinite));
    }

    #[test]
    fn pack_and_unpack_are_little_endian_float32() {
        let one = [0x00, 0x00, 0x80, 0x3F];
        let minus_two = [0x00, 0x00, 0x00, 0xC0];
        assert_eq!(pack(&[1.0, -2.0]), [one, minus_two].concat());
        assert_eq!(pack(&[1e300]), [0x00, 0x00, 0x80, 0x7F]);
        assert_eq!(unpack(&one), Ok(vec![1.0f32]));
        assert_eq!(unpack(&[0x00, 0x00, 0x80]), Err(Error::BadBlobLength));
    }

    #[test]
    fn cosine_rejects_vectors_of_different_lengths() {
        assert_eq!(cosine(&[1.0, 0.0], &[0.6, 0.8]), Ok(0.6));
        assert_eq!(cosine(&[1.0], &[1.0, 0.0]), Err(Error::LengthMismatch));
        let pool = [PoolRow::new(1, 1, vec![1.0, 0.0])];
        assert_eq!(
            nearest(&[1.0], &pool, DEFAULT_K),
            Err(Error::LengthMismatch)
        );
    }

    #[test]
    fn nearest_carries_the_pool_rows_kickback_flags() {
        let pool = [
            PoolRow::new(1, 1, vec![1.0]),
            PoolRow {
                kicked_back: true,
                ..PoolRow::new(2, 1, vec![1.0])
            },
            PoolRow {
                reviewer_kicked: true,
                ..PoolRow::new(3, 1, vec![1.0])
            },
            PoolRow {
                kicked_back: true,
                reviewer_kicked: true,
                ..PoolRow::new(4, 3, vec![1.0])
            },
        ];
        let votes: Vec<Vec<(u8, f64)>> = nearest(&[1.0], &pool, DEFAULT_K)
            .unwrap()
            .iter()
            .map(Neighbour::votes)
            .collect();
        assert_eq!(
            votes,
            [
                vec![(1, 1.0)],
                vec![(2, 1.0)],
                vec![(1, 0.5), (2, 0.5)],
                vec![(3, 1.0)],
            ]
        );
    }
}
