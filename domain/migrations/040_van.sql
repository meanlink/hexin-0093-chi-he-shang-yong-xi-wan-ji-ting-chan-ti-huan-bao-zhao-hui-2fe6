CREATE TABLE van_manifests(
    van TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    depot TEXT NOT NULL,
    fit_time INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('planned','loaded')),
    plan TEXT NOT NULL,
    loaded TEXT
);
