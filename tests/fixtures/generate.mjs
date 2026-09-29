// Synthetic NIST result-file fixtures.
//
// One fixture per shape the parser must handle, written in the exact format NIST
// MS Search produces (see the dsh-nist design note 1.5, kept in the workspace's
// docs/dsh-nist/, outside this repo). The compound names are invented on
// purpose: this repository must not carry library-derived data, and a fixture that
// reproduces the format's edge cases tests the parser just as well as a capture
// would. If a real capture is ever needed, keep it out of the repository.
//
// A single search producing 10 hits, with every field variation the real format
// shows: a query name carrying the search verdict, hits from two libraries, an
// entry with no CAS number (written as CAS:0), a name containing commas and a
// trailing dash, an MF/RMF inversion (RMF lower than MF), and Prob values that
// span several orders of magnitude.
const TEN_HITS = `Unknown: sample-01 RT12.3456 GC-EI            Compound in Library Factor = -714
Hit 1  : <<Alpha-example>>;<<C5H2Cl3N>>; MF: 800; RMF: 850; Prob: 55.50; CAS:100-00-1; Mw: 181; Lib: <<mainlib>>; Id: 12345; RI: 123456.
Hit 2  : <<Beta-example>>;<<C5H2Cl3N>>; MF: 853; RMF: 829; Prob: 14.70; CAS:100-00-2; Mw: 181; Lib: <<mainlib>>; Id: 235621; RI: 1410213.
Hit 3  : <<Gamma-example, 3,4,5-trisubstituted->>;<<C6H2Cl3NO2>>; MF: 804; RMF: 809; Prob: 3.50; CAS:0; Mw: 225; Lib: <<mainlib>>; Id: 235626; RI: 1410715.
Hit 4  : <<Delta-example>>;<<C4H2Cl2FN3>>; MF: 786; RMF: 791; Prob: 2.03; CAS:100-00-4; Mw: 181; Lib: <<mainlib>>; Id: 235150; RI: 1361176.
Hit 5  : <<Epsilon-example>>;<<C4Cl3N3O2>>; MF: 761; RMF: 833; Prob: 0.94; CAS:0; Mw: 227; Lib: <<mainlib>>; Id: 1816; RI: 1410479.
Hit 6  : <<Zeta-example dimer>>;<<C6H4Cl4>>; MF: 756; RMF: 772; Prob: 0.81; CAS:0; Mw: 216; Lib: <<mainlib>>; Id: 186681; RI: 1410399.
Hit 7  : <<Eta-example triazole>>;<<C2HBrClN3>>; MF: 753; RMF: 939; Prob: 0.75; CAS:100-00-7; Mw: 181; Lib: <<mainlib>>; Id: 237708; RI: 1410579.
Hit 8  : <<Theta-example, dichloro->>;<<C5H2Cl3NO2S>>; MF: 752; RMF: 825; Prob: 0.73; CAS:0; Mw: 245; Lib: <<mainlib>>; Id: 186794; RI: 1410576.
Hit 9  : <<Iota-example>>;<<C6H4Cl2>>; MF: 748; RMF: 824; Prob: 0.65; CAS:100-00-9; Mw: 146; Lib: <<replib>>; Id: 31369; RI: 1360890.
Hit 10 : <<Kappa-example>>;<<C6H3ClF3N>>; MF: 739; RMF: 885; Prob: 0.50; CAS:100-00-10; Mw: 181; Lib: <<replib>>; Id: 31390; RI: 1409951.
`

// A search whose result is truncated by a small "Hits to Print", from a different
// library set: proves the parser does not assume a hit count or a library name.
const TWO_HITS = `Unknown: sample-02 RT1.0000 GC-EI              Compound in Library Factor = -100
Hit 1  : <<Lambda-example>>;<<C6H6>>; MF: 882; RMF: 882; Prob: 75.25; CAS:200-00-1; Mw: 78; Lib: <<replib>>; Id: 14494; RI: 1409594.
Hit 2  : <<Mu-example>>;<<C6H6>>; MF: 735; RMF: 735; Prob: 2.69; CAS:200-00-2; Mw: 78; Lib: <<mainlib>>; Id: 68123; RI: 1409645.
`

// A completed search that matched nothing: the whole file is one line.
const NO_HITS = 'Unknown: sample-03                       *No Hits found*\n'

// What a result file looks like when the automation ran but the profile searched a
// library family that cannot match the submitted spectrum type: same verdict, but
// with the library factor present.
const NO_HITS_WITH_FACTOR =
  'Unknown: sample-04 RT2.0000 MS2               Compound in Library Factor = -1  *No Hits found*\n'

export const FIXTURES = {
  tenHits: { name: 'srcrest-ten-hits.txt', text: TEN_HITS },
  twoHits: { name: 'srcrest-two-hits.txt', text: TWO_HITS },
  noHits: { name: 'srcrest-no-hits.txt', text: NO_HITS },
  noHitsWithFactor: { name: 'srcrest-no-hits-with-factor.txt', text: NO_HITS_WITH_FACTOR },
}
