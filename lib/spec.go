package sequoia

import (
	"fmt"
	"strings"
)

type RbacSpec struct {
	Name       string
	Password   string
	Roles      string
	AuthDomain string `yaml:"auth_domain"`
}

type BucketSpec struct {
	Name                            string
	Names                           []string
	Count                           uint8
	Ram                             string
	Replica                         *uint8
	Type                            string
	Eviction                        string
	DDocs                           string
	DDocSpecs                       []DDocSpec
	Compression                     string
	TTL                             string
	BucketScopes                    string
	Storage                         string
	Durability                      string
	EncryptionKeyID                 *uint8 `default:"0"`
	DekRotateEvery                  string `yaml:"dekRotateEvery"`
	DekLifetime                     string `yaml:"dekLifetime"`
	// Sub-day-precision overrides. couchbase-cli --dek-rotate-every / --dek-lifetime
	// only accept integer days; the bucket REST endpoint accepts integer seconds
	// for the same settings. When these are set, OverrideBucketDekTimingSeconds()
	// runs after CreateBuckets() and POSTs them to /pools/default/buckets/<name>.
	DekRotateEverySeconds           string `yaml:"dekRotateEverySeconds"`
	DekLifetimeSeconds              string `yaml:"dekLifetimeSeconds"`
	EnableEncryptionAtRest          bool   `yaml:"enableEncryptionAtRest"`
	EnableClientCertificateHandling bool   `yaml:"enable_client_certificate_handling"`
	HistoryRetentionBytes           string
	HistoryRetentionSeconds         string
	EnableHistoryRetentionByDefault string
	Rank                            string
	ConflictResolution              string
	Vbuckets                        string
	BucketScopeSpec                 []BucketScopeSpec
	EnableContinuousBackup          bool   `yaml:"enable_continuous_backup"`
	ContinuousBackupInterval        string `yaml:"continuous_backup_interval"`
	ContinuousBackupLocation        string `yaml:"continuous_backup_location"`
	ContinuousBackupRetentionPeriod uint64 `yaml:"continuous_backup_retention_period"`
	BucketThrottleReserved          uint64 `yaml:"bucketThrottleReserved"`
	BucketThrottleHardLimit         uint64 `yaml:"bucketThrottleHardLimit"`
	// Tombstone purge interval in days, passed as --purge-interval to
	// bucket-create. For ephemeral buckets this sets ep_ephemeral_metadata_purge_age
	// (default 1 day), which the cluster-wide setting-compaction value does not
	// affect. On couchbase buckets couchbase-cli also turns on per-bucket
	// auto-compaction, overriding the cluster compaction settings.
	PurgeInterval string `yaml:"purge_interval"`
}

type BucketScopeSpec struct {
	Name        string
	Collections string
}

type ServerSpec struct {
	Name                            string
	Names                           []string
	Count                           uint8
	CountOffset                     uint8
	Ram                             string
	IndexRam                        string `yaml:"index_ram"`
	FtsRam                          string `yaml:"fts_ram"`
	AnalyticsRam                    string `yaml:"analytics_ram"`
	EventingRam                     string `yaml:"eventing_ram"`
	RestUsername                    string `yaml:"rest_username"`
	RestPassword                    string `yaml:"rest_password"`
	CapellaUsername                 string `yaml:"capella_username"`
	CapellaPassword                 string `yaml:"capella_password"`
	CapellaAccess                   string `yaml:"capella_access"`
	CapellaSecret                   string `yaml:"capella_secret"`
	AWSAccess                       string `yaml:"aws_access_key"`
	AWSSecret                       string `yaml:"aws_secret_key"`
	SSHUsername                     string `yaml:"ssh_username"`
	SSHPassword                     string `yaml:"ssh_password"`
	RestPort                        string `yaml:"rest_port"`
	ViewPort                        string `yaml:"view_port"`
	FTSPort                         string `yaml:"fts_port"`
	QueryPort                       string `yaml:"query_port"`
	EventingPort                    string `yaml:"eventing_port"`
	BackupPort                      string `yaml:"backup_port"`
	AnalyticsPort                   string `yaml:"analytics_port"`
	InitNodes                       uint8  `yaml:"init_nodes"`
	DataPath                        string `yaml:"data_path"`
	IndexPath                       string `yaml:"index_path"`
	AnalyticsPath                   string `yaml:"analytics_path"`
	IndexStorage                    string `yaml:"index_storage"`
	DekRotateEvery                  string `yaml:"dekRotateEvery"`
	DekLifetime                     string `yaml:"dekLifetime"`
	DekRotateEverySeconds           string `yaml:"dekRotateEverySeconds"` // config/audit/log/other DEKs, seconds
	DekLifetimeSeconds              string `yaml:"dekLifetimeSeconds"`    // (OverrideServerDekTimingSeconds)
	EnableEncryptionAtRest          bool   `yaml:"enable_encryption_at_rest"`
	EnableConfigEncryptionAtRest    bool   `yaml:"enable_config_encryption_at_rest"`
	EnableAuditEncryptionAtRest     bool   `yaml:"enable_audit_encryption_at_rest"`
	EnableLogEncryptionAtRest       bool   `yaml:"enable_log_encryption_at_rest"`
	EnableOtherEncryptionAtRest     bool   `yaml:"enable_other_encryption_at_rest"`
	EnableDiagEvalOnNonLocalHosts   bool   `yaml:"enable_diag_eval_on_non_local_hosts"`
	BypassEncryptionRestrictions    bool   `yaml:"bypass_encryption_restrictions"`
	EnableClientCertificateHandling bool   `yaml:"enable_client_certificate_handling"`
	Buckets                         string
	BucketSpecs                     []BucketSpec
	NodesActive                     uint8
	Services                        map[string]uint8
	NodeServices                    map[string][]string
	Users                           string
	RbacSpecs                       []RbacSpec
	NumberOfBuckets                 string
}

type SyncGatewaySpec struct {
	Name        string `yaml:"name"`
	Names       []string
	Count       uint8  `yaml:"count"`
	ClusterName string `yaml:"cluster"`
	Bucket      string `yaml:"bucket"`
	BucketUser  string `yaml:"bucketuser"`
	Server      ServerSpec
	CountOffset uint8
}

type AccelSpec struct {
	Name        string
	Names       []string
	Count       uint8
	CountOffset uint8
}

type LoadBalancerSpec struct {
	Name string
}

type ViewSpec struct {
	Name   string
	Map    string
	Reduce string
}

type DDocSpec struct {
	Name      string
	Views     string
	ViewSpecs []ViewSpec
}

type ScopeSpec struct {
	Buckets      []BucketSpec
	Servers      []ServerSpec
	SyncGateways []SyncGatewaySpec
	Accels       []AccelSpec
	LoadBalancer LoadBalancerSpec
	Views        []ViewSpec
	DDocs        []DDocSpec `yaml:"ddocs"`
	Users        []RbacSpec
	BucketScopes []BucketScopeSpec
}

func (s *ServerSpec) InitNodeServices() {

	var i uint8
	numNodes := s.InitNodes
	numIndexNodes := s.Services["index"]
	numQueryNodes := s.Services["query"]
	numFtsNodes := s.Services["fts"]
	numDataNodes := s.Services["data"]
	numEventingNodes := s.Services["eventing"]
	numBackupNodes := s.Services["backup"]
	numAnalyticsNodes := s.Services["analytics"]
	// Arbiter (serviceless) nodes - mapped to couchbase-cli's "manager-only"
	// service when the cluster is built. Internally we always use "arbiter".
	numArbiterNodes := s.Services["arbiter"]
	customIndexStart := s.Services["index_start"]
	customQueryStart := s.Services["query_start"]
	customFtsStart := s.Services["fts_start"]
	customEventingStart := s.Services["eventing_start"]
	customBackupStart := s.Services["backup_start"]
	customAnalyticsStart := s.Services["analytics_start"]
	customArbiterStart := s.Services["arbiter_start"]

	s.NodeServices = make(map[string][]string)

	// Spread Strategy
	// make first set of nodes data
	// and second set eventing to avoid
	// overlapping if possible when specific
	// number of service types provided

	// Arbiter (serviceless) nodes default to the last positions and are
	// exclusive: no other services are placed on them.
	arbiterStartPos := numNodes - numArbiterNodes
	if customArbiterStart > 0 {
		// override
		arbiterStartPos = customArbiterStart - 1
	}
	if arbiterStartPos >= numNodes {
		arbiterStartPos = 0
	}

	analyticsStartPos := numNodes - numQueryNodes - numIndexNodes - numFtsNodes - numEventingNodes - numAnalyticsNodes - numBackupNodes
	if customAnalyticsStart > 0 {
		// override
		analyticsStartPos = customAnalyticsStart - 1
	}
	if customAnalyticsStart >= numNodes {
		analyticsStartPos = 0
	}

	eventingStartPos := numNodes - numQueryNodes - numIndexNodes - numFtsNodes - numEventingNodes - numBackupNodes
	if customEventingStart > 0 {
		// override
		eventingStartPos = customEventingStart - 1
	}
	if eventingStartPos >= numNodes {
		eventingStartPos = 0
	}

	backupStartPos := numNodes - numQueryNodes - numIndexNodes - numFtsNodes - numBackupNodes
	if customBackupStart > 0 {
		// override
		backupStartPos = customBackupStart - 1
	}
	if backupStartPos >= numNodes {
		backupStartPos = 0
	}

	indexStartPos := numNodes - numQueryNodes - numIndexNodes - numFtsNodes
	if customIndexStart > 0 {
		// override
		indexStartPos = customIndexStart - 1
	}
	if indexStartPos >= numNodes {
		indexStartPos = 0
	}

	queryStartPos := numNodes - numQueryNodes - numFtsNodes
	if customQueryStart > 0 {
		// override
		queryStartPos = customQueryStart - 1
	}
	if queryStartPos >= numNodes {
		queryStartPos = 0
	}

	// fts defaults on last machine
	// override with fts_start
	ftsStartPos := numNodes - numFtsNodes
	if customFtsStart > 0 {
		// override
		ftsStartPos = customFtsStart - 1
	}
	if ftsStartPos >= numNodes {
		ftsStartPos = 0
	}

	for i = 0; i < numNodes; i = i + 1 {
		name := s.Names[i]
		s.NodeServices[name] = []string{}

		// arbiter is an exclusive service: a node assigned as an arbiter
		// cannot run any other service, so we skip the rest of the service
		// distribution for that node.
		if i >= arbiterStartPos && numArbiterNodes > 0 {
			s.NodeServices[name] = append(s.NodeServices[name], "arbiter")
			numArbiterNodes--
			continue
		}

		if i >= analyticsStartPos && numAnalyticsNodes > 0 {
			s.NodeServices[name] = append(s.NodeServices[name], "analytics")
			numAnalyticsNodes--
		}
		if i >= eventingStartPos && numEventingNodes > 0 {
			s.NodeServices[name] = append(s.NodeServices[name], "eventing")
			numEventingNodes--
		}
		if i >= backupStartPos && numBackupNodes > 0 {
			s.NodeServices[name] = append(s.NodeServices[name], "backup")
			numBackupNodes--
		}
		if i >= indexStartPos && numIndexNodes > 0 {
			s.NodeServices[name] = append(s.NodeServices[name], "index")
			numIndexNodes--
		}
		if i >= ftsStartPos && numFtsNodes > 0 {
			s.NodeServices[name] = append(s.NodeServices[name], "fts")
			numFtsNodes--
		}
		if i >= queryStartPos && numQueryNodes > 0 {
			s.NodeServices[name] = append(s.NodeServices[name], "query")
			numQueryNodes--
		}
		if numDataNodes > 0 {
			s.NodeServices[name] = append(s.NodeServices[name], "data")
			numDataNodes--
		} else if i == 0 { // must add data to orchestrator
			s.NodeServices[name] = append(s.NodeServices[name], "data")
		}

		// must have at least data service
		if len(s.NodeServices[name]) == 0 {
			s.NodeServices[name] = append(s.NodeServices[name], "data")
		}
	}
}

func (s *ScopeSpec) ApplyToAllServers(operation func(string, *ServerSpec)) {
	s.ApplyToServers(operation, 0, 0)
}

func (s *ScopeSpec) ApplyToAllServersAsync(operation func(string, *ServerSpec, chan bool)) {

	waitChans := []chan bool{}
	for i, server := range s.Servers {
		endIdx := len(server.Names)

		for _, serverName := range server.Names[:endIdx] {
			c := make(chan bool)

			// allowed apply func to modify server
			go operation(serverName, &s.Servers[i], c)
			waitChans = append(waitChans, c)
		}
	}

	for _, c := range waitChans {
		<-c
	}
}

func (s *ScopeSpec) ApplyToAllSyncGateway(operation func(string, string, string, []string, string, string, string, *[]SyncGatewaySpec)) {
	s.ApplyToSyncGateway(operation, 0, 0)
}

func (s *ScopeSpec) ApplyToSyncGateway(operation func(string, string, string, []string, string, string, string, *[]SyncGatewaySpec),
	startIdx int, endIdx int) {

	useLen := false
	if endIdx == 0 {
		useLen = true
	}

	for _, sgw := range s.SyncGateways {
		if useLen {
			endIdx = len(sgw.Names)
		}
		for _, sgwName := range sgw.Names[startIdx:endIdx] {
			cbs := sgw.Server.Names
			sshUser := sgw.Server.SSHUsername
			sshPwd := sgw.Server.SSHPassword
			bucketName := ""
			if sgw.Bucket == "" {
				bucketName = sgw.Server.BucketSpecs[0].Names[0]
			} else {
				bucketName = sgw.Bucket
			}

			// processing bucket username and password
			username := ""
			if sgw.BucketUser == "" {
				busers := strings.Split(sgw.Server.Users, ",")
				username = busers[0]
			} else {
				username = sgw.BucketUser
			}
			var password string

			for _, user := range s.Users {
				if user.Name == username {
					password = user.Password
					break
				}
			}

			// allowed apply func to modify server
			operation(sgwName, sshUser, sshPwd, cbs, bucketName, username, password, &s.SyncGateways)
		}
	}
}

func (s *ScopeSpec) ApplyToAllSyncGatewayAsync(operation func(string, *SyncGatewaySpec, chan bool)) {

	waitChans := []chan bool{}
	for i, syncGateway := range s.SyncGateways {
		endIdx := len(syncGateway.Names)
		for _, syncGatewayName := range syncGateway.Names[:endIdx] {
			c := make(chan bool)
			// allowed apply func to modify server
			go operation(syncGatewayName, &s.SyncGateways[i], c)
			waitChans = append(waitChans, c)
		}
	}

	for _, c := range waitChans {
		<-c
	}
}

func (s *ScopeSpec) ApplyToAllAccelsAsync(operation func(string, *AccelSpec, chan bool)) {

	waitChans := []chan bool{}
	for i, accel := range s.Accels {
		endIdx := len(accel.Names)
		for _, accelName := range accel.Names[:endIdx] {
			c := make(chan bool)
			// allowed apply func to modify server
			go operation(accelName, &s.Accels[i], c)
			waitChans = append(waitChans, c)
		}
	}

	for _, c := range waitChans {
		<-c
	}
}

func (s *ScopeSpec) ApplyToServers(operation func(string, *ServerSpec),
	startIdx int, endIdx int) {

	useLen := false
	if endIdx == 0 {
		useLen = true
	}

	for i, server := range s.Servers {
		if useLen {
			endIdx = len(server.Names)
		}
		for _, serverName := range server.Names[startIdx:endIdx] {
			// allowed apply func to modify server
			operation(serverName, &s.Servers[i])
		}
	}
}

func (s *ScopeSpec) ToAttr(attr string) string {

	switch attr {

	case "rest_username":
		return "RestUsername"
	case "rest_password":
		return "RestPassword"
	case "capella_username":
		return "CapellaUsername"
	case "capella_password":
		return "CapellaPassword"
	case "capella_access":
		return "CapellaAccess"
	case "capella_secret":
		return "CapellaSecret"
	case "AWSAccess":
		return "aws_access_key"
	case "AWSSecret":
		return "aws_secret_key"
	case "ssh_username":
		return "SSHUsername"
	case "ssh_password":
		return "SSHPassword"
	case "name":
		return "Name"
	case "ram":
		return "Ram"
	case "rest_port":
		return "RestPort"
	case "view_port":
		return "ViewPort"
	case "query_port":
		return "QueryPort"
	case "fts_port":
		return "FTSPort"
	case "eventing_port":
		return "EventingPort"
	case "backup_port":
		return "BackupPort"
	case "analytics_port":
		return "AnalyticsPort"
	}

	return ""
}

func (s *ScopeSpec) ForCluster(name string) ServerSpec {
	var spec ServerSpec
	for _, cluster := range s.Servers {
		if cluster.Name == name {
			spec = cluster
			break
		}
	}
	return spec
}

func NewScopeSpec(fileName string) ScopeSpec {

	var spec ScopeSpec
	if strings.Index(fileName, ".ini") > 0 {
		spec = SpecFromIni(fileName)
	} else {
		spec = SpecFromYaml(fileName)
	}

	return spec
}

func SpecFromYaml(fileName string) ScopeSpec {
	var spec ScopeSpec
	// init from yaml
	ReadYamlFile(fileName, &spec)
	ConfigureSpec(&spec)
	return spec
}

func ConfigureSpec(spec *ScopeSpec) {

	// map views to name
	viewNameMap := make(map[string]ViewSpec)
	for _, view := range spec.Views {
		viewNameMap[view.Name] = view
	}
	// map ddocs to views
	ddocNameMap := make(map[string]DDocSpec)
	for i, ddoc := range spec.DDocs {
		for _, viewName := range CommaStrToList(ddoc.Views) {
			if view, ok := viewNameMap[viewName]; ok == true {
				spec.DDocs[i].ViewSpecs = append(spec.DDocs[i].ViewSpecs, view)
			}
		}
		ddocNameMap[ddoc.Name] = spec.DDocs[i]
	}

	// map scope to buckets
	scopeNameMap := make(map[string]BucketScopeSpec)
	for _, scopeName := range spec.BucketScopes {
		scopeNameMap[scopeName.Name] = scopeName
	}

	// init bucket section of spec
	bucketNameMap := make(map[string]BucketSpec)
	for i, bucket := range spec.Buckets {
		spec.Buckets[i].Names = ExpandBucketName(bucket.Name, bucket.Count, 1)
		if spec.Buckets[i].Type == "" {
			spec.Buckets[i].Type = "couchbase"
		}

		if bucket.DDocs != "" {
			ddocNames := CommaStrToList(bucket.DDocs)
			for _, ddocName := range ddocNames {
				if views, ok := ddocNameMap[ddocName]; ok == true {
					spec.Buckets[i].DDocSpecs = append(spec.Buckets[i].DDocSpecs, views)
				}
			}
		}
		bucketNameMap[bucket.Name] = spec.Buckets[i]

		if bucket.BucketScopes != "" {
			collectionScope := CommaStrToList(bucket.BucketScopes)
			for _, collectionScopeName := range collectionScope {
				if scope, ok := scopeNameMap[collectionScopeName]; ok {
					spec.Buckets[i].BucketScopeSpec = append(spec.Buckets[i].BucketScopeSpec, scope)
				}
			}
		}
		//fmt.Printf("%+v\n", spec.Buckets)
	}

	// init server section of spec
	for i, server := range spec.Servers {
		if server.Name == "" {
			server.Name = RandHostStr(6)
			spec.Servers[i].Name = server.Name
		}
		spec.Servers[i].Names = ExpandServerName(server.Name, server.Count, 1)
		spec.Servers[i].BucketSpecs = make([]BucketSpec, 0)

		// map server buckets to bucket objects
		bucketList := CommaStrToList(spec.Servers[i].Buckets)
		for _, bucketName := range bucketList {
			if bucketSpec, ok := bucketNameMap[bucketName]; ok {
				spec.Servers[i].BucketSpecs = append(spec.Servers[i].BucketSpecs, bucketSpec)
			}
		}

		// map servers to user objects
		userList := CommaStrToList(spec.Servers[i].Users)
		spec.Servers[i].RbacSpecs = make([]RbacSpec, 0)
		for _, userName := range userList {
			for _, rbacSpec := range spec.Users {
				if rbacSpec.Name == userName {
					spec.Servers[i].RbacSpecs = append(spec.Servers[i].RbacSpecs, rbacSpec)
					break
				}
			}
		}

		// init node services
		spec.Servers[i].InitNodeServices()
	}

	// Add Sync Gateway names to spec
	for i, syncGateway := range spec.SyncGateways {
		spec.SyncGateways[i].Name = syncGateway.Name
		spec.SyncGateways[i].Names = ExpandServerName(syncGateway.Name, syncGateway.Count, 1)

		for _, server := range spec.Servers {
			if spec.SyncGateways[i].ClusterName == server.Name {
				spec.SyncGateways[i].Server = server
				break
			}
		}
	}

	// Add Accel names to spec
	for i, accel := range spec.Accels {
		spec.Accels[i].Names = ExpandServerName(accel.Name, accel.Count, 1)
	}
}

// some common defaults when not defined in yaml scope
func SetYamlSpecDefaults(spec *ServerSpec) {
	if spec.RestUsername == "" {
		spec.RestUsername = "Administrator"
	}
	if spec.RestPassword == "" {
		spec.RestPassword = "password"
	}

}

func SpecFromIni(fileName string) ScopeSpec {
	spec := ScopeSpec{
		Servers: []ServerSpec{},
		Buckets: []BucketSpec{},
	}
	cfg := ReadIniFile(fileName)

	// clusters are sections of servers (not named [servers])
	// servers
	serverSpec := ServerSpec{
		NodeServices: make(map[string][]string),
		Names:        []string{},
	}
	clusterName := RandStr(6)
	serverSpec.Name = clusterName + ".st.couchbase.com"

	// parse testrunner style
	for i, serverKey := range cfg.Section("servers").Keys() {
		serverSpec.Count = uint8(i + 1)
		name := fmt.Sprintf("%s-%d.st.couchbase.com",
			clusterName,
			serverSpec.Count)
		if len(cfg.Section("servers").Keys()) == 1 {
			name = fmt.Sprintf("%s.st.couchbase.com", clusterName)

		}
		serverSpec.Names = append(serverSpec.Names, name)
		section := cfg.Section(serverKey.String())
		if username := section.Key("rest_username"); username.String() != "" {
			serverSpec.RestUsername = username.String()
		} else {
			serverSpec.RestUsername = "Administrator"
		}
		if password := section.Key("rest_password"); password.String() != "" {
			serverSpec.RestPassword = password.String()
		} else {
			serverSpec.RestPassword = "password"
		}
		if username := section.Key("ssh_username"); username.String() != "" {
			serverSpec.SSHUsername = username.String()
		} else {
			serverSpec.SSHUsername = "root"
		}
		if password := section.Key("ssh_password"); password.String() != "" {
			serverSpec.SSHPassword = password.String()
		} else {
			serverSpec.SSHPassword = "couchbase"
		}

		if services := section.Key("services"); services.String() != "" {
			svcString := services.String()
			svcString = strings.Replace(svcString, "kv", "data", 1)
			svcString = strings.Replace(svcString, "n1ql", "query", 1)
			serverSpec.NodeServices[name] = CommaStrToList(svcString)
		}
		serverSpec.Ram = "60%"
	}

	// parse for generic init
	if sec, err := cfg.GetSection("cluster"); err == nil {
		count := 4
		if key, err := sec.GetKey("num_containers"); err == nil {
			count, _ = key.Int()
		}
		for i := 0; i < count; i = i + 1 {
			serverSpec.Count = uint8(i + 1)
			name := fmt.Sprintf("%s-%d.st.couchbase.com",
				clusterName,
				serverSpec.Count)
			if len(cfg.Section("servers").Keys()) == 1 {
				name = fmt.Sprintf("%s.st.couchbase.com", clusterName)
			}
			serverSpec.Names = append(serverSpec.Names, name)
		}
	}

	serverSpec.InitNodes = serverSpec.Count
	spec.Servers = append(spec.Servers, serverSpec)
	return spec

}
