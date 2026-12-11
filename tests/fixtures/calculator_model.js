// Copy of the <script id="model"> block of the draft risk-model questionnaire (model v0.1-draft).
// Kept verbatim so tests/make_calculator_golden.js can run the original JavaScript and
// tests/test_asset_model.py can compare asset_model.py against it. Do not edit by hand:
// when the questionnaire changes, paste its model block below this header, re-run
// `node tests/make_calculator_golden.js`, and port the same change to asset_model.py.
var MODEL = {
  version: "0.1-draft",
  groups: {
    impact: ["cif","data","integrity","blast"],
    financial: ["fraud","breach","outage","tamper","aimisuse","pivot"],
    nonfin: ["customers","reputation","regulatory"],
    exposure: ["reach","hosting","ai","tech","threat"],
    change: ["velocity","lastchange","aicode"],
    assurance: ["history","gates","findings","detect"]
  },
  fields: {
    type: {label:"Asset type", def:"api", opts:[["web","Web application",0],["api","API or backend service",0],["mobile","Mobile app",0],["infra","Infrastructure or platform",0],["aisys","AI system",0],["saas","Third-party SaaS",0]]},
    agent: {label:"AI agent testing for this asset", def:"pilot", opts:[["pilot","Pilot only, cannot carry assurance",0],["approved","Approved for assurance",1]]},
    cif: {label:"Supports a critical or important function (per function register)", def:"direct", opts:[["no","No",0],["indirect","Indirectly, as a dependency or shared platform",3],["direct","Yes, directly",4]]},
    data: {label:"Most sensitive data handled", def:"conf", opts:[["public","Public",0],["internal","Internal",1],["conf","Confidential, including customer personal data",3],["secret","Secret: credentials, keys, payment authentication data",4]]},
    integrity: {label:"What the asset can change", def:"pay", opts:[["read","Nothing, read-only",0],["data","Customer or internal records",2],["pay","Payments, limits or entitlements",4]]},
    blast: {label:"What depends on it", def:"few", opts:[["none","Nothing, standalone",0],["few","A few other assets",2],["shared","Many: identity, API gateway, CI/CD, secrets",4]]},
    fraud: {label:"Unauthorised payments or fraud", def:"b4", opts:[["none","Not possible on this asset",0],["b1","Below €100k",1],["b2","Below €1M",2],["b3","Below €10M",3],["b4","€10M or more",4]]},
    breach: {label:"Customer data breach", def:"b3", opts:[["none","Not possible on this asset",0],["b1","Below €100k",1],["b2","Below €1M",2],["b3","Below €10M",3],["b4","€10M or more",4]]},
    outage: {label:"Outage or destruction of the service", def:"b3", opts:[["none","Not possible on this asset",0],["b1","Below €100k",1],["b2","Below €1M",2],["b3","Below €10M",3],["b4","€10M or more",4]]},
    tamper: {label:"Manipulated balances, records or reports", def:"b3", opts:[["none","Not possible on this asset",0],["b1","Below €100k",1],["b2","Below €1M",2],["b3","Below €10M",3],["b4","€10M or more",4]]},
    aimisuse: {label:"AI gives harmful output or takes unauthorised actions", def:"b2", opts:[["none","Not possible on this asset",0],["b1","Below €100k",1],["b2","Below €1M",2],["b3","Below €10M",3],["b4","€10M or more",4]]},
    pivot: {label:"Stepping stone to other systems", def:"b2", opts:[["none","Not possible on this asset",0],["b1","Below €100k",1],["b2","Below €1M",2],["b3","Below €10M",3],["b4","€10M or more",4]]},
    customers: {label:"Customers harmed in the worst scenario", def:"c4", opts:[["c0","None",0],["c1","Below 1,000",1],["c2","Below 10,000",2],["c3","Below 100,000",3],["c4","100,000 or more",4]]},
    reputation: {label:"Reputational damage in the worst scenario", def:"r3", opts:[["r0","None",0],["r1","Trade press or a few complaints",1],["r2","National media for some days",2],["r3","Sustained national coverage, customers leaving",3],["r4","International coverage, loss of trust in the bank",4]]},
    regulatory: {label:"Regulatory consequence in the worst scenario", def:"g3", opts:[["g0","None",0],["g1","Internal reporting only",1],["g2","Notification to supervisor or data protection authority",2],["g3","Major incident report and supervisory follow-up",3],["g4","Sanction, licence condition or capital add-on",4]]},
    reach: {label:"Reachable from", def:"inetauth", opts:[["isolated","Isolated segment",0],["internal","Internal network",1],["partner","Partners or VPN",2],["inetauth","Internet, behind authentication",3],["inetopen","Internet, with unauthenticated surface",4]]},
    hosting: {label:"Who runs it", def:"cloud", opts:[["own","In-house, own data centre",0],["cloud","In-house, on public cloud",1],["managed","Third party manages it",2],["saas","SaaS, multi-tenant",3]]},
    ai: {label:"AI in the asset", def:"rag", opts:[["none","None",0],["llm","LLM feature, no tools, no internal data",1],["rag","LLM with retrieval over internal or customer data",3],["agent","Agent that calls tools or takes actions",4]]},
    tech: {label:"Technology state", def:"modern", opts:[["modern","Supported, current stack",0],["mixed","Some outdated components",2],["legacy","Legacy or end-of-life components",4]]},
    threat: {label:"Current threat against this asset", def:"none", opts:[["none","No specific threat known",0],["sector","Technique or actor active against the sector",2],["stack","Active exploitation of this technology or one of its components",4]]},
    velocity: {label:"Release frequency", def:"weekly", opts:[["rare","Fewer than four a year",0],["monthly","Monthly",1],["weekly","Weekly",3],["daily","Daily or continuous",4]]},
    lastchange: {label:"Change since the last manual test", def:"minor", opts:[["none","None",0],["minor","Minor functional changes",1],["sig","Significant: authentication, authorisation, crypto, data flows, architecture",4],["new","New asset, never tested",4]]},
    aicode: {label:"AI-generated code in the asset", def:"reviewed", opts:[["low","Little or none",0],["reviewed","Substantial, with human review",2],["unknown","Unknown",2],["light","Substantial, lightly reviewed or agent-written",4]]},
    history: {label:"Findings in earlier pentests", def:"medium", opts:[["nohist","No test history",0],["clean2","None or low only, in two or more full-scope tests",0],["clean1","None or low only, in one full-scope test",0],["medium","Medium findings",0],["high","High or critical findings",0],["repeat","High findings of the same kind came back",0]]},
    gates: {label:"Pipeline gates: SAST, DAST, SCA, secrets, IaC", def:"all", opts:[["none","None",0],["partial","Some, or not blocking",0.4],["all","All five, mandatory and blocking",1]]},
    findings: {label:"Open findings", def:"clean", opts:[["high","High or critical open past deadline",0],["medium","Medium findings past deadline",0.5],["clean","Nothing past deadline",1]]},
    detect: {label:"Detection coverage", def:"partial", opts:[["none","No SOC use cases for this asset",0],["partial","Use cases exist, not validated",0.5],["valid","Validated in a purple-team exercise",1]]}
  }
};
function val(f,k){var o=MODEL.fields[f].opts;for(var i=0;i<o.length;i++){if(o[i][0]===k)return o[i][2];}return 0;}
function combine(v){var m=Math.max.apply(null,v),s=0;for(var i=0;i<v.length;i++)s+=v[i];return (0.6*m+0.4*s/v.length)/4;}
function assess(a){
  var g=MODEL.groups,n={};
  Object.keys(MODEL.fields).forEach(function(f){n[f]=val(f,a[f]);});
  var Itech=combine(g.impact.map(function(f){return n[f];}));
  var biz=g.financial.concat(g.nonfin).map(function(f){return n[f];}).sort(function(x,y){return y-x;});
  var F=(0.6*biz[0]+0.4*(biz[0]+biz[1]+biz[2])/3)/4;
  var NF=Math.max(n.customers,n.reputation,n.regulatory);
  var nfName=NF===0?"None":(n.customers===NF?"Customer harm":n.reputation===NF?"Reputational":"Regulatory")+", level "+NF+" of 4";
  var I=0.5*Itech+0.5*F;
  var worst=Math.max(n.fraud,n.breach,n.outage,n.tamper,n.aimisuse,n.pivot);
  var bandName=["No scenario possible","Below €100k","Below €1M","Below €10M","€10M or more"][worst];
  var mid=[0,0.03,0.3,3,30][worst];
  var E=combine(g.exposure.map(function(f){return n[f];}));
  var C=combine(g.change.map(function(f){return n[f];}));
  var HM={nohist:[1,1],clean2:[0.85,2],clean1:[0.93,1.4],medium:[1,1],high:[1.1,0.7],repeat:[1.2,0.5]};
  var histVoid=(a.lastchange==="sig"||a.lastchange==="new")&&a.history!=="nohist"&&a.history!=="medium";
  var hm=histVoid&&(a.history==="clean1"||a.history==="clean2")?[1,1]:HM[a.history];
  var L=Math.min(1,(0.65*E+0.35*C)*hm[0]);
  var blocked=a.findings==="high";
  var days=Math.max(0,Number(a.days)||0);
  var hl={rare:540,monthly:365,weekly:180,daily:120}[a.velocity]*(n.reach>=3?0.75:1)*hm[1];
  var conf=a.lastchange==="new"?0:Math.pow(0.5,days/hl);
  if(a.lastchange==="sig") conf=Math.min(conf,0.25);
  var A=blocked?0:(n.gates+conf+n.findings+n.detect)/4;
  var credit=0.30*A;
  var sc=function(l){return Math.round(100*Math.sqrt((0.1+0.9*I)*(0.1+0.9*l)));};
  var inherent=sc(L), score=sc(L*(1-credit));
  var base=score>=70?1:score>=50?2:score>=30?3:4, tier=base, floors=[], flags=[];
  var cif=n.cif>=3, inet=n.reach>=3, agentOK=a.agent==="approved";
  function raise(t,why){if(t<tier){tier=t;}if(t<base||t===tier){floors.push(why);}}
  if(cif&&base>2) raise(2,"Supports a critical or important function: at least Tier 2.");
  if(a.cif==="direct"&&inet&&base>1) raise(1,"Direct CIF that is reachable from the internet: Tier 1.");
  if(a.data==="secret"&&inet&&base>2) raise(2,"Secret data reachable from the internet: at least Tier 2.");
  if(a.ai==="agent"&&base>2) raise(2,"Agent that takes actions: at least Tier 2.");
  if(a.reach==="inetopen"&&base>3) raise(3,"Unauthenticated internet surface: at least Tier 3.");
  if(a.integrity==="pay"&&a.fraud==="none") flags.push("The asset can change payments, yet fraud is marked not possible. Record why, or correct it.");
  if(a.integrity!=="pay"&&a.fraud!=="none") flags.push("A fraud loss is entered, yet the asset cannot change payments. Record the attack path that makes it possible.");
  if(n.data>=3&&a.breach==="none") flags.push("The asset holds confidential data, yet a data breach is marked not possible. Record why, or correct it.");
  if(cif&&a.outage==="none") flags.push("The asset supports a CIF, yet an outage is marked not possible. Record why, or correct it.");
  if(a.blast==="shared"&&a.pivot==="none") flags.push("Many assets depend on this one, yet it is marked as no stepping stone. Record why, or correct it.");
  if(n.ai>=1&&a.aimisuse==="none") flags.push("The asset contains AI, yet AI misuse is marked not possible. Record why, or correct it.");
  if(n.ai===0&&a.aimisuse!=="none") flags.push("An AI misuse loss is entered, yet the asset is marked as having no AI. Correct one of the two.");
  if(n.integrity>=2&&a.tamper==="none") flags.push("The asset can change records, yet manipulation is marked not possible. Record why, or correct it.");
  if(n.data>=3&&n.reach>=3&&n.reputation<=1) flags.push("Confidential data on an internet-reachable asset with little or no reputational damage. Check that rating.");
  if(n.data>=3&&a.breach!=="none"&&n.customers===0) flags.push("A customer data breach is possible, yet no customers are marked as harmed. Check that rating.");
  if(n.customers>=3&&n.regulatory<=1) flags.push("Many customers harmed with little or no regulatory consequence. Check that rating.");
  if(histVoid&&(a.history==="clean1"||a.history==="clean2")) flags.push("The clean history is ignored: the asset is new or changed significantly, so earlier results say little about it.");
  if((a.history==="clean1"||a.history==="clean2")&&a.aicode==="light") flags.push("Clean history, yet much of the code is now AI-written with light review. Earlier results may not describe the current code.");
  if(a.history==="repeat") flags.push("The same kind of high finding came back. Treat it as a root-cause problem in the team or design, and test more often until it stops.");
  if(worst===0) flags.push("No loss scenario is marked possible. The loss-weighted priority is zero.");
  if(blocked) flags.push("High or critical findings are past deadline. Assurance credit is removed and a retest is required when they are fixed.");
  if(a.lastchange==="new") flags.push("New asset: full manual pentest before go-live, whatever the tier. The tier sets what happens after that.");
  if(a.lastchange==="sig") flags.push("Significant change: delta test on the changed components" + (tier<=2?" before release.":" within 30 days of release."));
  if(n.hosting>=2) flags.push("Run by a third party: confirm the contract gives a right to test before scoping.");
  if(a.aicode==="unknown") flags.push("AI-generated code share is unknown. It is scored as substantial; measure it.");
  if(tier<=3&&!agentOK&&tier>1) flags.push("Agent testing is pilot-only, so this tier is delivered with human effort for now.");

  var thr={1:0.5,2:0.35,3:0.2}[tier]||0, reasons=[], pct=Math.round(conf*100);
  if(a.lastchange==="new") reasons.push("New asset with no test evidence.");
  if(a.lastchange==="sig") reasons.push("A significant change has invalidated most of the earlier evidence.");
  if(tier<=3&&a.lastchange!=="new"&&conf<thr) reasons.push("Evidence confidence is "+pct+"%, below the "+Math.round(thr*100)+"% this tier needs.");
  var yp=false;
  if(cif&&yp&&days>365) reasons.push("More than 12 months since the last pentest on an asset supporting a CIF, which the chosen policy does not allow.");
  if(a.threat==="stack"&&a.lastchange!=="new"&&days>30) reasons.push("This technology is being actively exploited and the last test is more than 30 days old.");
  var daysLeft=tier<=3?Math.round(hl*Math.log(1/thr)/Math.LN2-days):Infinity;
  if(cif&&yp) daysLeft=Math.min(daysLeft,365-Math.round(days));
  var state=reasons.length?"due":tier===4?"baseline":daysLeft<=30?"watch":"assured";
  var status={state:state,label:{due:"Test now",watch:"Drifting",assured:"Assured",baseline:"Baseline"}[state],reasons:reasons,conf:conf,halfLife:Math.round(hl),daysLeft:daysLeft,threshold:thr,
    rule:tier===4?"No test evidence is required. Only a trigger makes this asset test-due.":"Test-due when evidence confidence drops below "+Math.round(thr*100)+"%, or when a trigger fires."+(cif&&yp?" Policy backstop: never more than 12 months without a pentest.":"")};
  var names={1:"Tier 1 Expert-led",2:"Tier 2 Hybrid",3:"Tier 3 Automated-first",4:"Tier 4 Baseline"};
  var plan={};
  if(tier===1){
    plan.method="Manual pentest by senior testers with source and design access."+(agentOK?" Agent runs first for breadth and regression; testers spend their time on logic, authorisation and chaining.":" Agent may run alongside as a pilot, its results are not counted as assurance.");
    plan.interval="12 months at most.";
    plan.between=inet?(agentOK?"Agent test on every release, findings validated by a tester.":"DAST on every release and a delta test on each significant change."):"Delta test on each significant change.";
  } else if(tier===2){
    plan.method=agentOK?"Agent-led test. A tester validates every finding and tests business logic and authorisation by hand.":"Time-boxed manual pentest limited to the modules below. Switches to agent-led once agent testing is approved.";
    plan.interval=cif?"12 months at most.":"18 months at most.";
    plan.between="Delta test on each significant change."+(inet&&agentOK?" Agent test on every release.":"");
  } else if(tier===3){
    plan.method=agentOK?"Agent test with human review of every high finding and a sample of the rest.":"Authenticated automated scan plus a time-boxed manual check.";
    plan.interval=agentOK?"Automated test every 12 months. Manual test only on a trigger.":"Automated scan every 12 months, manual check every 24 months.";
    plan.between="Pipeline gates. Delta test on a significant change.";
  } else {
    plan.method="No scheduled pentest. Pipeline gates and vulnerability scanning carry the assurance.";
    plan.interval="None. Tested only when a trigger fires.";
    plan.between="Pipeline gates and scanning.";
  }
  plan.env=tier<=2?"Production-like acceptance environment with production configuration. Exposed surface is also checked in production.":"Acceptance environment.";

  var badHist=a.history==="high"||a.history==="repeat", drivers=[];
  if(a.cif==="direct") drivers.push("Critical function: scenario-based pentest by senior testers against the loss scenarios rated highest.");
  if(badHist) drivers.push("Past vulnerabilities: regression pentest on the weakness classes found before"+(a.history==="repeat"?", plus a root-cause review with the team.":"."));
  if(n.ai>=1) drivers.push("AI in the asset: AI red-team test"+(a.ai==="agent"?" covering tool abuse and the privileges of the agent.":a.ai==="rag"?" covering data leakage through retrieval.":" covering prompt injection and output handling."));
  if(a.lastchange==="new") drivers.push("New asset: full pentest before go-live.");
  if(a.lastchange==="sig") drivers.push("Significant change: delta pentest on the changed components.");
  if(a.velocity==="weekly"||a.velocity==="daily") drivers.push("Frequent releases: test of changed components on each release, automated once agent testing is approved.");
  if(a.threat==="stack") drivers.push("Active exploitation of this technology: targeted test for that weakness within days.");
  if(a.threat==="sector") drivers.push("Threat active in the sector: threat-led test that replays the technique in use.");
  if(a.tech==="legacy") drivers.push("End-of-life components: test of the known weaknesses and the controls that compensate for them.");
  if(inet) drivers.push("Internet exposure: recurring test of the external attack surface, automated.");
  var quiet=a.velocity==="rare"&&a.lastchange==="none"&&!badHist&&n.ai===0&&a.threat==="none"&&!inet&&a.cif!=="direct"&&a.tech!=="legacy";
  var parked=quiet&&(!cif||!yp)&&tier<=3, light=quiet&&cif&&yp;
  if(parked){
    status.state="parked";status.label="No pentest";status.reasons=[];
    status.rule="No pentest while the asset stays unchanged. A release, a new threat, a new AI feature or new exposure brings it back.";
    plan.method="No pentest. Vulnerability scanning and monitoring of components carry the assurance.";
    plan.between="Scanning, and a watch on its components for newly exploited vulnerabilities.";
    plan.env="Not applicable.";
    flags=flags.filter(function(x){return x.indexOf("Agent testing is pilot-only")!==0;});
  } else if(light){
    plan.method="No manual pentest while the asset stays unchanged. One automated test a year, reviewed by a tester, to meet the yearly duty for assets supporting a CIF.";
  }
  if(quiet&&(a.tech!=="modern"||a.gates==="none")) flags.push("Unchanged does not mean safe. Old components collect known vulnerabilities, so skipping the pentest depends on scanning and component monitoring being in place.");
  if(cif&&!yp&&parked&&(n.integrity>=4||n.data>=4)) flags.push("Scanning alone finds no authorisation or business logic flaws, and this asset handles payments or secrets. Record why no pentest is acceptable.");
  if(!drivers.length) drivers.push(quiet?"No threat driver is active for this asset.":"No specific driver. Testing follows the score and the evidence clock.");
  var oblig=[];
  if(cif){
    oblig.push("An appropriate test at least once a year (DORA Art. 24(6)). Met by the vulnerability scanning that always runs. Keep the scan evidence for this asset, because it carries the duty.");
    oblig.push("Automated vulnerability scanning at least weekly (Delegated Regulation 2024/1774 Art. 10).");
    oblig.push("Candidate for TLPT scope, which runs on live production (DORA Art. 26).");
    oblig.push("Testers must be independent of the team that builds and runs the asset (DORA Art. 24(4)).");
  } else {
    oblig.push("No DORA yearly floor. The risk-based interval applies, and scanning frequency follows the asset classification.");
  }

  var objectives=[];
  var objText={fraud:"Show whether an attacker can move money or change limits without authorisation.",breach:"Show whether an attacker can extract customer data in bulk.",outage:"Show whether an attacker can stop or destroy the service, without doing it.",pivot:"Show which other systems an attacker reaches from this asset.",tamper:"Show whether an attacker can alter balances, records or reports without being detected.",aimisuse:"Show whether the AI can be driven to take unauthorised actions or give harmful output to customers."};
  if(tier<=3){g.financial.forEach(function(f){if(n[f]>=3)objectives.push(objText[f]);});
    if(!objectives.length){var top=g.financial.slice().sort(function(x,y){return n[y]-n[x];})[0];if(n[top]>0)objectives.push(objText[top]);}}
  var Lres=L*(1-credit), index=mid*(0.1+0.9*Lres);
  var scope=[];
  if(tier===4){ scope.push("No manual scope. Pipeline gates and scanning apply."); }
  else {
    scope.push("Authentication, session handling and access control, horizontal and vertical.");
    var byType={web:"Injection, client-side flaws and server-side request handling.",api:"Object-level and function-level authorisation on every endpoint, mass assignment, rate limits.",mobile:"Client storage, certificate pinning, and the API behind the app.",infra:"Configuration, segmentation, privileged access paths, secrets handling.",aisys:"Model and data supply chain, guardrail bypass, logging of prompts and outputs.",saas:"Tenant configuration, SSO and provisioning, integration credentials."};
    scope.push(byType[a.type]);
    if(a.integrity==="pay") scope.push("Payment and entitlement logic by hand: limit bypass, four-eyes bypass, replay, race conditions.");
    if(n.data>=3) scope.push("Data extraction paths: bulk export, direct object references, logs, backups.");
    if(inet) scope.push("External attack surface: exposed hosts, forgotten endpoints, credential stuffing resistance.");
    if(a.blast==="shared") scope.push("Lateral movement: what an attacker reaches from here, trust relationships, shared secrets.");
    if(n.ai>=1) scope.push("Prompt injection, direct and indirect, and unsafe handling of model output.");
    if(n.ai>=3) scope.push("Retrieval layer: data leaking across users and entitlements.");
    if(a.ai==="agent") scope.push("Tool and MCP abuse, excessive agency, privileges of the agent identity, bypass of human approval.");
    if(n.aicode>=2) scope.push("Code review of AI-generated changes in authorisation, crypto and input handling.");
    if(n.hosting>=2) scope.push("Third party: if there is no right to test, review the provider's independent test evidence and test your own configuration and integration points.");
    if(a.tech==="legacy") scope.push("Known-vulnerable components and the compensating controls around them.");
    if(a.lastchange==="sig") scope.push("Delta scope: the changed components and everything that trusts them.");
    if(tier<=2&&n.detect<1) scope.push("Detection check: confirm the SOC sees the test activity.");
  }
  if(parked){scope=["No manual scope while the asset stays unchanged."];objectives=[];}
  var triggers=["Significant change to authentication, authorisation, crypto, data flows or architecture","Reachability increases, for example internal to internet","New AI capability, especially tool access","Incident, or threat intelligence naming this stack","Critical vulnerability with a public exploit in a component","Operation moves to a third party"];
  return {drivers:drivers,nfName:nfName,status:status,days:days,I:I,Itech:Itech,F:F,bandName:bandName,index:index,objectives:objectives,E:E,C:C,L:L,A:A,credit:credit,inherent:inherent,score:score,baseTier:base,tier:tier,tierName:names[tier],floors:floors,flags:flags,plan:plan,oblig:oblig,scope:scope,triggers:triggers,cif:cif};
}
if(typeof module!=="undefined"){module.exports={MODEL:MODEL,assess:assess};}
