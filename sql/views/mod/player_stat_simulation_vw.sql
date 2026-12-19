-- Public read-only view over the latest player-stat simulation snapshot.
--
-- One row per (mode, game_date, game_id, team_id, player_id, stat): the newest
-- prediction_date for that fixture. `mode = 'ex_ante'` includes the DNP zero
-- mass; `mode = 'conditional'` is conditional on the player taking the floor.
-- `sim_p_zero` is the probability of a zero in that mode. Minutes and usage
-- summaries are repeated on every stat row so the view is self-contained.
CREATE OR REPLACE VIEW mod.player_stat_simulation_vw AS
WITH latest AS (
    SELECT
        b.*,
        row_number() OVER (
            PARTITION BY b.mode, b.game_date, b.game_id, b.team_id, b.player_id, b.stat
            ORDER BY b.prediction_date DESC, b.generated_at DESC
        ) AS rn
    FROM mod.player_stat_simulation_base b
)
SELECT
    prediction_date,
    mode,
    game_date,
    game_id,
    team_id,
    player_id,
    stat,
    season,
    team_abbreviation,
    opponent,
    player_name,
    p_play,
    minutes_mean,
    minutes_p10,
    minutes_p50,
    minutes_p90,
    usage_mean,
    pace_mean,
    sim_mean,
    sim_sd,
    sim_p10,
    sim_p25,
    sim_p50,
    sim_p75,
    sim_p90,
    sim_p95,
    sim_p_zero,
    sim_hdi80_lo,
    sim_hdi80_hi,
    sim_hdi50_lo,
    sim_hdi50_hi,
    threshold_1,
    threshold_2,
    threshold_3,
    threshold_4,
    threshold_5,
    threshold_6,
    threshold_7,
    threshold_8,
    p_ge_1,
    p_ge_2,
    p_ge_3,
    p_ge_4,
    p_ge_5,
    p_ge_6,
    p_ge_7,
    p_ge_8,
    sim_draws,
    model_version,
    stats_model_version,
    generated_at
FROM latest
WHERE rn = 1;
