-- Tables of the bot, for an empty database (a test server). An existing
-- database already has them: nothing changes there.
CREATE TABLE IF NOT EXISTS timers (
    user_id VARCHAR(30) NOT NULL PRIMARY KEY,
    ban BOOL NOT NULL,
    mute BOOL NOT NULL,
    endBan CHAR(25),
    endMute CHAR(25)
);
CREATE TABLE IF NOT EXISTS jac (
    user_id VARCHAR(30) NOT NULL PRIMARY KEY,
    link CHAR(40) NOT NULL,
    date CHAR(40) NOT NULL
);
CREATE TABLE IF NOT EXISTS warn_user (
    user_id VARCHAR(30) NOT NULL PRIMARY KEY,
    warnings INT NOT NULL,
    kicks INT NOT NULL,
    bans INT NOT NULL,
    tag CHAR(150) NOT NULL
) CHARACTER SET utf8mb4;
CREATE TABLE IF NOT EXISTS warn_reasons (
    id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id VARCHAR(30) NOT NULL,
    reason VARCHAR(150)
) CHARACTER SET utf8mb4;
CREATE TABLE IF NOT EXISTS new_users (
    user_id VARCHAR(30) NOT NULL PRIMARY KEY,
    msg_count INT NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS kill_board (
    user_id VARCHAR(30) NOT NULL PRIMARY KEY,
    counter INT NOT NULL DEFAULT 0
);
