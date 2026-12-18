'use strict';

/* ---------------- 3D 立体建模视图 ----------------
   每个座位固定放一个坐姿小人，位置一次建好就不再变动；
   检测结果只用来标记座位上的人是否睡岗（衣服/光环变红），不参与换座。
*/
(() => {
  const toggleBtn = document.getElementById('twinToggle');
  const panel = document.getElementById('twin');
  const canvas = document.getElementById('twinCanvas');
  const stage = document.getElementById('twinStage');
  const camBar = document.getElementById('twinCams');
  const closeBtn = document.getElementById('twinClose');
  const infoEl = document.getElementById('twinInfo');
  if (!toggleBtn || !panel || !canvas || !stage || typeof THREE === 'undefined') return;

  const ROOM = { w: 12.6, d: 13.0, h: 3.15 };
  const MODEL_H = 1.62; // 人形模型自身高度（米）
  const GREEN = 0x34d399;
  const RED = 0xef4444;
  const HOODIE = 0xe6e9ec; // 正常状态的卫衣颜色，参考图里的浅灰白
  const MAX_PEOPLE = 15; // 3D 场景最多同时显示 15 个小人
  const SLEEP_HOLD_MS = 1200; // 睡岗要连续成立 1.2 秒才变色，避免红绿乱闪

  const clamp = (v, a, b) => Math.min(b, Math.max(a, v));

  class Twin3D {
    constructor() {
      this.renderer = new THREE.WebGLRenderer({ canvas, antialias: true });
      this.renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));
      this.scene = new THREE.Scene();
      this.scene.background = new THREE.Color(0x070a0f);
      this.scene.fog = new THREE.Fog(0x070a0f, 20, 36);
      this.camera = new THREE.PerspectiveCamera(46, 1, 0.1, 120);

      this.yaw = 0.34;
      this.pitch = 0.46;
      this.dist = 19.6;
      // 教室里的座位（椅子）与吊扇，供人物就座匹配和动画使用
      this.seats = [];
      this.fans = [];

      this.scene.add(new THREE.AmbientLight(0xaebccd, 0.5));
      const key = new THREE.DirectionalLight(0xcfe8ff, 0.9);
      key.position.set(-6, 10, 7);
      this.scene.add(key);
      const fill = new THREE.DirectionalLight(0xffc98a, 0.4);
      fill.position.set(7, 5, -8);
      this.scene.add(fill);

      this.world = new THREE.Group();
      this.scene.add(this.world);
      this.buildRoom();


      this.geoBody = new THREE.CylinderGeometry(0.17, 0.24, 1.2, 10);
      this.geoHead = new THREE.SphereGeometry(0.16, 14, 10);
      this.geoRing = new THREE.RingGeometry(0.3, 0.44, 26);

      // 卡通小人共用的部件：卫衣、灰裤子、白球鞋、肤色、头发，做出参考图那种 3D 人像
      this.geo = {
        head: new THREE.SphereGeometry(0.115, 16, 12),
        hair: new THREE.SphereGeometry(0.122, 16, 12, 0, Math.PI * 2, 0, Math.PI * 0.62),
        torso: new THREE.CylinderGeometry(0.175, 0.15, 0.52, 14),
        hood: new THREE.SphereGeometry(0.14, 12, 10, 0, Math.PI * 2, 0, Math.PI * 0.55),
        arm: new THREE.CylinderGeometry(0.043, 0.038, 0.46, 8),
        hand: new THREE.SphereGeometry(0.046, 8, 8),
        leg: new THREE.CylinderGeometry(0.056, 0.05, 0.78, 8),
        thigh: new THREE.BoxGeometry(0.13, 0.13, 0.38),
        calf: new THREE.CylinderGeometry(0.055, 0.048, 0.42, 8),
        shoe: new THREE.BoxGeometry(0.12, 0.07, 0.22),
        eye: new THREE.SphereGeometry(0.014, 8, 6),
        ring: new THREE.RingGeometry(0.26, 0.34, 22),
      };
      this.mat = {
        skin: new THREE.MeshStandardMaterial({ color: 0xe9b596, roughness: 0.72 }),
        hair: new THREE.MeshStandardMaterial({ color: 0x4b382a, roughness: 0.88 }),
        pants: new THREE.MeshStandardMaterial({ color: 0x8b8478, roughness: 0.9 }),
        shoe: new THREE.MeshStandardMaterial({ color: 0xf2f4f6, roughness: 0.8 }),
        eye: new THREE.MeshBasicMaterial({ color: 0x24211d }),
      };

      this.people = new Map(); // track -> { group, target, h, wide, seen, sleeping }
      this.camId = '';
      this.open = false;
      this.raf = 0;
      this.lastT = 0;
      this.lastInfo = 0;

      this._frame = this._frame.bind(this);
      this.resizeObserver = new ResizeObserver(() => this.resize());
      this.resizeObserver.observe(stage);
      this.bindControls();
    }

    /* ---------- 场景 ---------- */
    buildRoom() {
      const floor = new THREE.Mesh(
        new THREE.PlaneGeometry(ROOM.w, ROOM.d),
        new THREE.MeshStandardMaterial({ color: 0x0b111a, roughness: 0.95, metalness: 0.05 })
      );
      floor.rotation.x = -Math.PI / 2;
      this.world.add(floor);

      // 地面网格：按房间实际长宽铺，避免网格超出地面
      const gridPts = [];
      for (let x = -ROOM.w / 2; x <= ROOM.w / 2 + 1e-6; x += 0.8) {
        gridPts.push(x, 0, -ROOM.d / 2, x, 0, ROOM.d / 2);
      }
      for (let z = -ROOM.d / 2; z <= ROOM.d / 2 + 1e-6; z += 0.8) {
        gridPts.push(-ROOM.w / 2, 0, z, ROOM.w / 2, 0, z);
      }
      const gridGeo = new THREE.BufferGeometry();
      gridGeo.setAttribute('position', new THREE.Float32BufferAttribute(gridPts, 3));
      const grid = new THREE.LineSegments(
        gridGeo,
        new THREE.LineBasicMaterial({ color: 0x1b3444, transparent: true, opacity: 0.75 })
      );
      grid.position.y = 0.012;
      this.world.add(grid);

      // 房间轮廓线
      const edges = new THREE.LineSegments(
        new THREE.EdgesGeometry(new THREE.BoxGeometry(ROOM.w, ROOM.h, ROOM.d)),
        new THREE.LineBasicMaterial({ color: 0x2b4b64, transparent: true, opacity: 0.85 })
      );
      edges.position.y = ROOM.h / 2;
      this.world.add(edges);

      // 摄像头本体 + 视锥：说明这间屋子是从哪个机位看到的
      const camBody = new THREE.Mesh(
        new THREE.BoxGeometry(0.5, 0.32, 0.32),
        new THREE.MeshStandardMaterial({ color: 0x1f2b38, roughness: 0.6, emissive: 0x0a2a3d })
      );
      camBody.position.set(0, ROOM.h - 0.32, ROOM.d / 2 - 0.2);
      this.world.add(camBody);

      const apex = new THREE.Vector3(0, ROOM.h - 0.32, ROOM.d / 2 - 0.36);
      const farZ = -ROOM.d / 2 + 0.3;
      const halfW = ROOM.w / 2 - 0.3;
      const corners = [
        new THREE.Vector3(-halfW, 0.05, farZ),
        new THREE.Vector3(halfW, 0.05, farZ),
        new THREE.Vector3(halfW, ROOM.h - 0.1, farZ),
        new THREE.Vector3(-halfW, ROOM.h - 0.1, farZ),
      ];
      const pts = [];
      for (const c of corners) pts.push(apex.clone(), c.clone());
      for (let i = 0; i < corners.length; i += 1) {
        pts.push(corners[i].clone(), corners[(i + 1) % corners.length].clone());
      }
      const frustum = new THREE.BufferGeometry().setFromPoints(pts);
      this.world.add(
        new THREE.LineSegments(
          frustum,
          new THREE.LineBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.2 })
        )
      );

      this.buildClassroom();
    }

    /* 教室陈设：按监控画面里的电脑教室来搭——成排课桌带显示器、椅子可坐人，
       前方黑板，右墙窗户，顶部灯管和吊扇 */
    buildClassroom() {
      const wood = new THREE.MeshStandardMaterial({ color: 0xb08a63, roughness: 0.62, metalness: 0.06 });
      const metal = new THREE.MeshStandardMaterial({ color: 0x3b4550, roughness: 0.6, metalness: 0.5 });
      const seatMat = new THREE.MeshStandardMaterial({ color: 0x2b3542, roughness: 0.82 });
      const screenMat = new THREE.MeshStandardMaterial({
        color: 0x0d1a24,
        emissive: 0x1d4f6b,
        emissiveIntensity: 0.45,
        roughness: 0.35,
      });
      const boardMat = new THREE.MeshStandardMaterial({ color: 0x123c2c, roughness: 0.9, emissive: 0x06170f });
      const glassMat = new THREE.MeshStandardMaterial({
        color: 0x9fc7e8,
        roughness: 0.15,
        metalness: 0.1,
        transparent: true,
        opacity: 0.35,
        emissive: 0x16303f,
      });
      const lampMat = new THREE.MeshStandardMaterial({ color: 0xe8f1ff, emissive: 0xbfd9ff, emissiveIntensity: 0.9 });
      const doorMat = new THREE.MeshStandardMaterial({ color: 0xd9c9a8, roughness: 0.85 });

      // 前方黑板居中，和中间两列课桌对齐
      const board = new THREE.Mesh(new THREE.PlaneGeometry(6.2, 1.8), boardMat);
      board.position.set(0, 1.85, -ROOM.d / 2 + 0.06);
      this.world.add(board);
      const boardFrame = new THREE.LineSegments(
        new THREE.EdgesGeometry(new THREE.PlaneGeometry(6.4, 2.0)),
        new THREE.LineBasicMaterial({ color: 0x94a3b8, transparent: true, opacity: 0.55 })
      );
      boardFrame.position.set(0, 1.85, -ROOM.d / 2 + 0.07);
      this.world.add(boardFrame);
      const tray = new THREE.Mesh(new THREE.BoxGeometry(6.2, 0.05, 0.1), metal);
      tray.position.set(0, 0.9, -ROOM.d / 2 + 0.11);
      this.world.add(tray);
      const chalkPts = [];
      for (let i = 0; i < 9; i += 1) {
        const cx = -2.7 + (i % 3) * 1.9;
        const cy = 2.35 - Math.floor(i / 3) * 0.55;
        chalkPts.push(cx, cy, -ROOM.d / 2 + 0.075, cx + 1.15, cy - 0.08, -ROOM.d / 2 + 0.075);
      }
      const chalkGeo = new THREE.BufferGeometry();
      chalkGeo.setAttribute('position', new THREE.Float32BufferAttribute(chalkPts, 3));
      this.world.add(new THREE.LineSegments(
        chalkGeo, new THREE.LineBasicMaterial({ color: 0xd8e8dd, transparent: true, opacity: 0.26 })
      ));

      // 黑板上方的两个摄像头：一个偏左、一个居中（白色机身 + 黑色镜头）
      const camShell = new THREE.MeshStandardMaterial({ color: 0xf0f1ee, roughness: 0.5 });
      const boardCamLens = new THREE.MeshStandardMaterial({
        color: 0x1a1f26,
        roughness: 0.25,
        metalness: 0.4,
        emissive: 0x0b2a3d,
      });
      for (const cx of [-2.2, 0]) {
        const mount = new THREE.Mesh(new THREE.BoxGeometry(0.16, 0.1, 0.1), camShell);
        mount.position.set(cx, 2.94, -ROOM.d / 2 + 0.1);
        this.world.add(mount);
        const body = new THREE.Mesh(new THREE.BoxGeometry(0.3, 0.15, 0.15), camShell);
        body.position.set(cx, 2.85, -ROOM.d / 2 + 0.22);
        this.world.add(body);
        const lens = new THREE.Mesh(new THREE.CylinderGeometry(0.05, 0.05, 0.05, 12), boardCamLens);
        lens.rotation.x = Math.PI / 2;
        lens.position.set(cx, 2.85, -ROOM.d / 2 + 0.3);
        this.world.add(lens);
      }

      // 黑板下方的讲台
      const podium = new THREE.Mesh(new THREE.BoxGeometry(1.05, 1.02, 0.52), wood);
      podium.position.set(0, 0.51, -ROOM.d / 2 + 0.72);
      this.world.add(podium);
      const podiumTop = new THREE.Mesh(new THREE.BoxGeometry(1.18, 0.05, 0.62), wood);
      podiumTop.position.set(0, 1.045, -ROOM.d / 2 + 0.72);
      this.world.add(podiumTop);
      const podiumEdge = new THREE.LineSegments(
        new THREE.EdgesGeometry(new THREE.BoxGeometry(1.05, 1.02, 0.52)),
        new THREE.LineBasicMaterial({ color: 0x94a3b8, transparent: true, opacity: 0.3 })
      );
      podiumEdge.position.copy(podium.position);
      this.world.add(podiumEdge);

      /* 左侧第一排前面（对照实拍）：左墙窗+银色窗帘，靠墙一张白色设备桌，
         桌上 3D 打印机、显示器、小风扇、水杯；旁边灰白三抽屉柜、黑色网椅、
         黑色网椅前一张白色大桌、黄色木椅、白色塑料椅和挂着的黑书包，
         地上黄背包/橙色工具箱/蓝桶/纸箱 */
      // 黑色网椅前面那张白色大桌：左沿正好接上靠墙的设备桌
      const whiteTableMat = new THREE.MeshStandardMaterial({ color: 0xe6e7e3, roughness: 0.55 });
      const bigTop = new THREE.Mesh(new THREE.BoxGeometry(2.5, 0.07, 0.8), whiteTableMat);
      bigTop.position.set(-4.01, 0.75, -4.3);
      this.world.add(bigTop);
      const bigApron = new THREE.Mesh(new THREE.BoxGeometry(2.4, 0.12, 0.7), whiteTableMat);
      bigApron.position.set(-4.01, 0.66, -4.3);
      this.world.add(bigApron);
      for (const ox of [-1.15, 1.15]) {
        for (const oz of [-0.32, 0.32]) {
          const leg = new THREE.Mesh(new THREE.BoxGeometry(0.07, 0.72, 0.07), whiteTableMat);
          leg.position.set(-4.01 + ox, 0.36, -4.3 + oz);
          this.world.add(leg);
        }
      }
      // 桌面上的笔记本电脑
      const lapBase = new THREE.Mesh(new THREE.BoxGeometry(0.42, 0.02, 0.3), metal);
      lapBase.position.set(-4.4, 0.8, -4.28);
      this.world.add(lapBase);
      const lapScreen = new THREE.Mesh(new THREE.BoxGeometry(0.42, 0.27, 0.02), screenMat);
      lapScreen.position.set(-4.4, 0.93, -4.43);
      lapScreen.rotation.x = -0.24;
      this.world.add(lapScreen);

      // 左墙前段补一扇窗，两侧挂银色窗帘（照片里白色设备桌后面那扇）
      const leftWin = new THREE.Mesh(new THREE.PlaneGeometry(1.7, 1.5), glassMat);
      leftWin.rotation.y = Math.PI / 2;
      leftWin.position.set(-ROOM.w / 2 + 0.02, 1.85, -5.0);
      this.world.add(leftWin);
      const darkWin = new THREE.Mesh(
        new THREE.PlaneGeometry(1.5, 1.3),
        new THREE.MeshStandardMaterial({ color: 0x101519, roughness: 0.9 })
      );
      darkWin.rotation.y = Math.PI / 2;
      darkWin.position.set(-ROOM.w / 2 + 0.04, 1.85, -5.0);
      this.world.add(darkWin);
      const silverCurtain = new THREE.MeshStandardMaterial({ color: 0xc6cbce, roughness: 0.55, metalness: 0.15 });
      for (const cz of [-5.55, -4.45]) {
        const panel = new THREE.Mesh(new THREE.PlaneGeometry(0.7, 2.8), silverCurtain);
        panel.rotation.y = Math.PI / 2;
        panel.position.set(-ROOM.w / 2 + 0.08, 1.55, cz);
        this.world.add(panel);
      }

      // 靠左墙的白色设备桌：桌面下是实心柜体，正面挂着插排
      const eqTop = new THREE.Mesh(
        new THREE.BoxGeometry(0.72, 0.05, 1.28),
        new THREE.MeshStandardMaterial({ color: 0xd6d7d2, roughness: 0.62 })
      );
      eqTop.position.set(-5.62, 0.78, -5.15);
      this.world.add(eqTop);
      const eqBody = new THREE.Mesh(
        new THREE.BoxGeometry(0.66, 0.7, 1.2),
        new THREE.MeshStandardMaterial({ color: 0xd9dad6, roughness: 0.7 })
      );
      eqBody.position.set(-5.62, 0.39, -5.15);
      this.world.add(eqBody);
      const strip = new THREE.Mesh(new THREE.BoxGeometry(0.05, 0.3, 0.08), seatMat);
      strip.position.set(-5.28, 0.5, -5.05);
      this.world.add(strip);
      for (let i = 0; i < 4; i += 1) {
        const socket = new THREE.Mesh(new THREE.BoxGeometry(0.02, 0.04, 0.04), metal);
        socket.position.set(-5.25, 0.6 - i * 0.06, -5.05);
        this.world.add(socket);
      }

      // 3D 打印机（白壳 + 橙色前脸）
      const printerMat = new THREE.MeshStandardMaterial({ color: 0xe8e9e6, roughness: 0.55 });
      const printer = new THREE.Mesh(new THREE.BoxGeometry(0.45, 0.5, 0.46), printerMat);
      printer.position.set(-5.62, 1.06, -5.6);
      this.world.add(printer);
      const printerFace = new THREE.Mesh(
        new THREE.BoxGeometry(0.34, 0.26, 0.03),
        new THREE.MeshStandardMaterial({ color: 0xe07a34, roughness: 0.5 })
      );
      printerFace.position.set(-5.62, 1.06, -5.36);
      this.world.add(printerFace);
      const printerGlass = new THREE.Mesh(new THREE.BoxGeometry(0.3, 0.22, 0.02), screenMat);
      printerGlass.position.set(-5.62, 1.08, -5.34);
      this.world.add(printerGlass);

      // 显示器（挂在桌面上）
      const eqMon = new THREE.Mesh(new THREE.BoxGeometry(0.04, 0.33, 0.5), screenMat);
      eqMon.position.set(-5.42, 1.06, -4.95);
      this.world.add(eqMon);
      const eqArm = new THREE.Mesh(new THREE.CylinderGeometry(0.02, 0.02, 0.3, 8), metal);
      eqArm.position.set(-5.4, 0.92, -4.95);
      this.world.add(eqArm);
      // 小白风扇、杯子、矿泉水
      const eqFan = new THREE.Mesh(
        new THREE.CylinderGeometry(0.1, 0.1, 0.12, 12),
        new THREE.MeshStandardMaterial({ color: 0xf4f4f2, roughness: 0.6 })
      );
      eqFan.position.set(-5.5, 0.88, -5.05);
      this.world.add(eqFan);
      const eqMug = new THREE.Mesh(new THREE.CylinderGeometry(0.045, 0.04, 0.1, 8), seatMat);
      eqMug.position.set(-5.5, 0.83, -4.75);
      this.world.add(eqMug);
      const eqBottle = new THREE.Mesh(
        new THREE.CylinderGeometry(0.04, 0.04, 0.26, 10),
        new THREE.MeshStandardMaterial({ color: 0xe8f3f8, transparent: true, opacity: 0.75, roughness: 0.3 })
      );
      eqBottle.position.set(-5.8, 0.93, -4.55);
      this.world.add(eqBottle);

      // 灰白三抽屉柜，靠前墙
      const cabGrey = new THREE.MeshStandardMaterial({ color: 0xd9dad6, roughness: 0.65 });
      const drawerCab = new THREE.Mesh(new THREE.BoxGeometry(0.9, 1.0, 0.5), cabGrey);
      drawerCab.position.set(-4.65, 0.5, -6.2);
      this.world.add(drawerCab);
      for (const dy of [0.82, 0.5, 0.18]) {
        const face = new THREE.Mesh(new THREE.BoxGeometry(0.82, 0.26, 0.02), metal);
        face.position.set(-4.65, dy, -5.94);
        this.world.add(face);
        const handle = new THREE.Mesh(new THREE.BoxGeometry(0.18, 0.025, 0.03), cabGrey);
        handle.position.set(-4.65, dy + 0.1, -5.92);
        this.world.add(handle);
      }

      // 黑色网椅（带五爪底座和头枕）
      const blackMesh = new THREE.MeshStandardMaterial({ color: 0x23262a, roughness: 0.75 });
      const gamingSeat = new THREE.Mesh(new THREE.BoxGeometry(0.5, 0.06, 0.5), blackMesh);
      gamingSeat.position.set(-4.55, 0.5, -5.0);
      this.world.add(gamingSeat);
      const gamingBack = new THREE.Mesh(new THREE.BoxGeometry(0.5, 0.62, 0.07), blackMesh);
      gamingBack.position.set(-4.55, 0.88, -5.24);
      this.world.add(gamingBack);
      const gamingHead = new THREE.Mesh(new THREE.BoxGeometry(0.26, 0.16, 0.06), blackMesh);
      gamingHead.position.set(-4.55, 1.24, -5.23);
      this.world.add(gamingHead);
      const gamingPole = new THREE.Mesh(new THREE.CylinderGeometry(0.03, 0.03, 0.44, 8), metal);
      gamingPole.position.set(-4.55, 0.27, -5.0);
      this.world.add(gamingPole);
      for (let i = 0; i < 5; i += 1) {
        const a = (i / 5) * Math.PI * 2;
        const foot = new THREE.Mesh(new THREE.BoxGeometry(0.3, 0.04, 0.06), metal);
        foot.position.set(-4.55 + Math.cos(a) * 0.16, 0.06, -5.0 + Math.sin(a) * 0.16);
        foot.rotation.y = a;
        this.world.add(foot);
      }

      // 黄色木面学生椅
      const woodSeat = new THREE.MeshStandardMaterial({ color: 0xc9b98a, roughness: 0.8 });
      const yChair = new THREE.Mesh(new THREE.BoxGeometry(0.4, 0.05, 0.4), woodSeat);
      yChair.position.set(-5.5, 0.45, -4.25);
      this.world.add(yChair);
      const yBack = new THREE.Mesh(new THREE.BoxGeometry(0.4, 0.35, 0.04), woodSeat);
      yBack.position.set(-5.5, 0.72, -4.45);
      this.world.add(yBack);
      for (const ox of [-0.17, 0.17]) {
        for (const oz of [-0.17, 0.17]) {
          const leg = new THREE.Mesh(new THREE.BoxGeometry(0.03, 0.44, 0.03), metal);
          leg.position.set(-5.5 + ox, 0.22, -4.25 + oz);
          this.world.add(leg);
        }
      }

      // 白色塑料椅 + 靠背上的黑书包
      const plasticWhite = new THREE.MeshStandardMaterial({ color: 0xf0f1ee, roughness: 0.6 });
      const wSeat = new THREE.Mesh(new THREE.BoxGeometry(0.42, 0.05, 0.42), plasticWhite);
      wSeat.position.set(-3.95, 0.45, -5.15);
      this.world.add(wSeat);
      const wBack = new THREE.Mesh(new THREE.BoxGeometry(0.42, 0.45, 0.05), plasticWhite);
      wBack.position.set(-3.95, 0.72, -5.36);
      this.world.add(wBack);
      for (const ox of [-0.18, 0.18]) {
        for (const oz of [-0.18, 0.18]) {
          const leg = new THREE.Mesh(new THREE.BoxGeometry(0.03, 0.44, 0.03), metal);
          leg.position.set(-3.95 + ox, 0.22, -5.15 + oz);
          this.world.add(leg);
        }
      }
      const packOnChair = new THREE.Mesh(
        new THREE.BoxGeometry(0.3, 0.4, 0.18),
        new THREE.MeshStandardMaterial({ color: 0x1c1e22, roughness: 0.85 })
      );
      packOnChair.position.set(-3.95, 0.85, -5.3);
      this.world.add(packOnChair);

      // 地上的黄背包、橙色工具箱、蓝桶、纸箱
      const yellowBag = new THREE.Mesh(
        new THREE.BoxGeometry(0.34, 0.42, 0.2),
        new THREE.MeshStandardMaterial({ color: 0xd8b23c, roughness: 0.85 })
      );
      yellowBag.position.set(-2.15, 0.21, -5.2);
      yellowBag.rotation.y = 0.25;
      this.world.add(yellowBag);
      const orangeBox = new THREE.Mesh(
        new THREE.BoxGeometry(0.46, 0.2, 0.26),
        new THREE.MeshStandardMaterial({ color: 0xd9622b, roughness: 0.7 })
      );
      orangeBox.position.set(-2.45, 0.1, -5.6);
      this.world.add(orangeBox);
      const blueBin = new THREE.Mesh(
        new THREE.CylinderGeometry(0.17, 0.15, 0.32, 12),
        new THREE.MeshStandardMaterial({ color: 0x2f5fa8, roughness: 0.7 })
      );
      blueBin.position.set(-2.85, 0.16, -5.75);
      this.world.add(blueBin);
      const cartonMat = new THREE.MeshStandardMaterial({ color: 0xb08a5e, roughness: 0.9 });
      const carton = new THREE.Mesh(new THREE.BoxGeometry(0.4, 0.35, 0.35), cartonMat);
      carton.position.set(-1.95, 0.18, -5.55);
      this.world.add(carton);

      // 前墙右侧墙上的告示纸
      const noticePaper = new THREE.Mesh(
        new THREE.PlaneGeometry(0.28, 0.38),
        new THREE.MeshStandardMaterial({ color: 0xf2f3f0, roughness: 0.9 })
      );
      noticePaper.position.set(-3.6, 1.6, -ROOM.d / 2 + 0.05);
      this.world.add(noticePaper);

      // 地上的线缆
      const wirePts = [
        -5.5, 0.03, -4.6, -0.9, 0.03, -3.55,
        -3.4, 0.03, -5.0, 0.8, 0.03, -3.1,
        -2.9, 0.03, -5.4, 3.4, 0.03, -2.6,
        -5.3, 0.03, -5.7, -1.4, 0.03, -3.2,
      ];
      const wireGeo = new THREE.BufferGeometry();
      wireGeo.setAttribute('position', new THREE.Float32BufferAttribute(wirePts, 3));
      this.world.add(new THREE.LineSegments(
        wireGeo, new THREE.LineBasicMaterial({ color: 0x141414 })
      ));

      /* 左侧后面（对照实拍）：左墙靠后的银灰窗帘，靠墙一摞纸箱压着黑包，
         一张黑色网椅，沿墙的金属设备桌（打印机、蓝色收纳箱、显示器、风扇、
         电热水壶），桌前两把灰色铁架学生椅，右边白色三抽屉柜和 A4 纸箱，
         地上蓝黄两色网线、粉色盒子、黑色电源 */
      const rearCurtain = new THREE.Mesh(new THREE.PlaneGeometry(1.6, 2.6), silverCurtain);
      rearCurtain.rotation.y = Math.PI / 2;
      rearCurtain.position.set(-ROOM.w / 2 + 0.09, 1.45, 5.5);
      this.world.add(rearCurtain);

      const cardboard = new THREE.MeshStandardMaterial({ color: 0xb98f62, roughness: 0.95 });
      const cardA = new THREE.Mesh(new THREE.BoxGeometry(0.86, 0.6, 0.62), cardboard);
      cardA.position.set(-5.8, 0.3, 4.05);
      this.world.add(cardA);
      const cardB = new THREE.Mesh(new THREE.BoxGeometry(0.78, 0.52, 0.56), cardboard);
      cardB.position.set(-5.8, 0.86, 4.03);
      this.world.add(cardB);
      const boxC = new THREE.Mesh(new THREE.BoxGeometry(0.6, 0.4, 0.46), cardboard);
      boxC.position.set(-5.82, 1.32, 4.0);
      this.world.add(boxC);
      const blackBag = new THREE.Mesh(
        new THREE.BoxGeometry(0.52, 0.16, 0.42),
        new THREE.MeshStandardMaterial({ color: 0x18191b, roughness: 0.92 })
      );
      blackBag.position.set(-5.82, 1.6, 4.0);
      blackBag.rotation.z = 0.06;
      this.world.add(blackBag);

      // 靠墙的金属设备桌
      const rearDeskMat = new THREE.MeshStandardMaterial({ color: 0xd8d4c8, roughness: 0.75 });
      const rearDesk = new THREE.Mesh(new THREE.BoxGeometry(0.66, 0.05, 1.9), rearDeskMat);
      rearDesk.position.set(-5.85, 0.75, 5.35);
      this.world.add(rearDesk);
      const rearShelf = new THREE.Mesh(new THREE.BoxGeometry(0.6, 0.03, 1.7), rearDeskMat);
      rearShelf.position.set(-5.85, 0.28, 5.35);
      this.world.add(rearShelf);
      for (const ox of [-0.28, 0.28]) {
        for (const oz of [-0.88, 0.88]) {
          const leg = new THREE.Mesh(new THREE.BoxGeometry(0.04, 0.73, 0.04), metal);
          leg.position.set(-5.85 + ox, 0.365, 5.35 + oz);
          this.world.add(leg);
        }
      }
      // 打印机
      const rearPrinter = new THREE.Mesh(
        new THREE.BoxGeometry(0.44, 0.32, 0.38),
        new THREE.MeshStandardMaterial({ color: 0x2b2d31, roughness: 0.6 })
      );
      rearPrinter.position.set(-5.85, 0.94, 4.75);
      this.world.add(rearPrinter);
      const printerTray = new THREE.Mesh(new THREE.BoxGeometry(0.4, 0.04, 0.12), rearDeskMat);
      printerTray.position.set(-5.85, 0.79, 4.57);
      this.world.add(printerTray);
      // 两个蓝色收纳箱 + 白色纸箱
      const blueBoxMat = new THREE.MeshStandardMaterial({ color: 0x3c9ad2, roughness: 0.7 });
      const binA = new THREE.Mesh(new THREE.BoxGeometry(0.34, 0.26, 0.3), blueBoxMat);
      binA.position.set(-5.85, 0.91, 5.15);
      this.world.add(binA);
      const binB = new THREE.Mesh(new THREE.BoxGeometry(0.34, 0.26, 0.3), blueBoxMat);
      binB.position.set(-5.85, 1.17, 5.15);
      this.world.add(binB);
      const whiteBox = new THREE.Mesh(
        new THREE.BoxGeometry(0.3, 0.2, 0.26),
        new THREE.MeshStandardMaterial({ color: 0xf2f2ee, roughness: 0.8 })
      );
      whiteBox.position.set(-5.85, 0.88, 5.55);
      this.world.add(whiteBox);
      const boxLabel = new THREE.Mesh(new THREE.BoxGeometry(0.2, 0.06, 0.01), blueBoxMat);
      boxLabel.position.set(-5.85, 0.92, 5.41);
      this.world.add(boxLabel);
      // 红色小电器、白风扇、电热水壶
      const redBox = new THREE.Mesh(
        new THREE.BoxGeometry(0.26, 0.14, 0.22),
        new THREE.MeshStandardMaterial({ color: 0xa83b3b, roughness: 0.6 })
      );
      redBox.position.set(-5.62, 0.84, 5.7);
      this.world.add(redBox);
      const rearFan = new THREE.Mesh(
        new THREE.CylinderGeometry(0.1, 0.1, 0.1, 12),
        new THREE.MeshStandardMaterial({ color: 0xf4f4f2, roughness: 0.6 })
      );
      rearFan.position.set(-5.6, 0.83, 5.95);
      this.world.add(rearFan);
      const kettle = new THREE.Mesh(
        new THREE.CylinderGeometry(0.09, 0.08, 0.22, 12),
        new THREE.MeshStandardMaterial({ color: 0xf3f3ef, roughness: 0.5 })
      );
      kettle.position.set(-5.62, 0.87, 5.35);
      this.world.add(kettle);
      // 显示器和主机
      const rearMon = new THREE.Mesh(new THREE.BoxGeometry(0.04, 0.33, 0.5), screenMat);
      rearMon.position.set(-5.58, 1.0, 6.1);
      this.world.add(rearMon);
      const rearMonStand = new THREE.Mesh(new THREE.BoxGeometry(0.05, 0.16, 0.05), metal);
      rearMonStand.position.set(-5.62, 0.86, 6.1);
      this.world.add(rearMonStand);
      const pcTower = new THREE.Mesh(
        new THREE.BoxGeometry(0.2, 0.45, 0.22),
        new THREE.MeshStandardMaterial({ color: 0x1e2024, roughness: 0.7 })
      );
      pcTower.position.set(-5.98, 0.98, 6.15);
      this.world.add(pcTower);

      // 桌前两把灰色铁架学生椅
      const greyMetal = new THREE.MeshStandardMaterial({ color: 0xd2d3cf, roughness: 0.7 });
      for (const [gx, gz] of [[-5.0, 3.9], [-4.72, 3.62]]) {
        const seat = new THREE.Mesh(new THREE.BoxGeometry(0.38, 0.04, 0.36), greyMetal);
        seat.position.set(gx, 0.45, gz);
        this.world.add(seat);
        const back = new THREE.Mesh(new THREE.BoxGeometry(0.38, 0.34, 0.04), greyMetal);
        back.position.set(gx, 0.72, gz - 0.18);
        this.world.add(back);
        for (const ox of [-0.16, 0.16]) {
          for (const oz of [-0.16, 0.16]) {
            const leg = new THREE.Mesh(new THREE.BoxGeometry(0.03, 0.44, 0.03), metal);
            leg.position.set(gx + ox, 0.22, gz + oz);
            this.world.add(leg);
          }
        }
      }

      // 纸箱旁边的黑色网椅（照片里靠墙那把）
      const rearBlackMesh = new THREE.MeshStandardMaterial({ color: 0x23262a, roughness: 0.75 });
      const rearChairSeat = new THREE.Mesh(new THREE.BoxGeometry(0.5, 0.06, 0.5), rearBlackMesh);
      rearChairSeat.position.set(-4.6, 0.5, 4.4);
      this.world.add(rearChairSeat);
      const rearChairBack = new THREE.Mesh(new THREE.BoxGeometry(0.5, 0.62, 0.07), rearBlackMesh);
      rearChairBack.position.set(-4.6, 0.88, 4.15);
      this.world.add(rearChairBack);
      const rearChairHead = new THREE.Mesh(new THREE.BoxGeometry(0.26, 0.16, 0.06), rearBlackMesh);
      rearChairHead.position.set(-4.6, 1.24, 4.16);
      this.world.add(rearChairHead);
      const rearChairPole = new THREE.Mesh(new THREE.CylinderGeometry(0.03, 0.03, 0.44, 8), metal);
      rearChairPole.position.set(-4.6, 0.27, 4.4);
      this.world.add(rearChairPole);
      for (let i = 0; i < 5; i += 1) {
        const a = (i / 5) * Math.PI * 2;
        const foot = new THREE.Mesh(new THREE.BoxGeometry(0.3, 0.04, 0.06), metal);
        foot.position.set(-4.6 + Math.cos(a) * 0.16, 0.06, 4.4 + Math.sin(a) * 0.16);
        foot.rotation.y = a;
        this.world.add(foot);
      }

      // 白色三抽屉柜，柜顶 A4 纸箱和打印纸
      const rearCab = new THREE.Mesh(
        new THREE.BoxGeometry(0.55, 0.75, 0.6),
        new THREE.MeshStandardMaterial({ color: 0xe7e7e2, roughness: 0.6 })
      );
      rearCab.position.set(-4.85, 0.375, 5.45);
      this.world.add(rearCab);
      for (const dy of [0.6, 0.37, 0.14]) {
        const face = new THREE.Mesh(new THREE.BoxGeometry(0.46, 0.19, 0.02), rearDeskMat);
        face.position.set(-4.85, dy, 5.14);
        this.world.add(face);
        const handle = new THREE.Mesh(new THREE.BoxGeometry(0.16, 0.025, 0.03), metal);
        handle.position.set(-4.85, dy + 0.06, 5.12);
        this.world.add(handle);
      }
      const a4Box = new THREE.Mesh(
        new THREE.BoxGeometry(0.3, 0.1, 0.4),
        new THREE.MeshStandardMaterial({ color: 0xf3f3ef, roughness: 0.85 })
      );
      a4Box.position.set(-4.85, 0.8, 5.5);
      this.world.add(a4Box);
      const rearSheet = new THREE.Mesh(
        new THREE.PlaneGeometry(0.26, 0.34),
        new THREE.MeshStandardMaterial({ color: 0xfbfbf8, roughness: 0.95 })
      );
      rearSheet.rotation.x = -Math.PI / 2;
      rearSheet.position.set(-4.85, 0.755, 5.32);
      this.world.add(rearSheet);

      // 地上的蓝黄网线、粉色盒子和黑色电源
      const cableBluePts = [
        -6.05, 0.03, 3.5, -4.95, 0.03, 3.85,
        -5.95, 0.03, 3.35, -5.15, 0.03, 3.9,
        -6.0, 0.03, 3.7, -5.2, 0.03, 3.45,
      ];
      const cableBlue = new THREE.BufferGeometry();
      cableBlue.setAttribute('position', new THREE.Float32BufferAttribute(cableBluePts, 3));
      this.world.add(new THREE.LineSegments(
        cableBlue, new THREE.LineBasicMaterial({ color: 0x2f5fa8 })
      ));
      const cableYellowPts = [
        -6.0, 0.03, 3.42, -4.9, 0.03, 3.7,
        -5.8, 0.03, 3.9, -5.05, 0.03, 3.4,
      ];
      const cableYellow = new THREE.BufferGeometry();
      cableYellow.setAttribute('position', new THREE.Float32BufferAttribute(cableYellowPts, 3));
      this.world.add(new THREE.LineSegments(
        cableYellow, new THREE.LineBasicMaterial({ color: 0xd8b23c })
      ));
      const pinkBox = new THREE.Mesh(
        new THREE.BoxGeometry(0.34, 0.16, 0.28),
        new THREE.MeshStandardMaterial({ color: 0xd98aa0, roughness: 0.8 })
      );
      pinkBox.position.set(-5.85, 0.08, 3.32);
      this.world.add(pinkBox);
      const blackUnit = new THREE.Mesh(
        new THREE.BoxGeometry(0.24, 0.18, 0.3),
        new THREE.MeshStandardMaterial({ color: 0x181a1d, roughness: 0.7 })
      );
      blackUnit.position.set(-5.52, 0.09, 3.42);
      this.world.add(blackUnit);

      // 右墙后部留一扇门（前门改到前方右侧，和照片一致）
      const doorGeo = new THREE.PlaneGeometry(1.05, 2.1);
      const backZ = ROOM.d / 2 - 1.35;
      const backDoor = new THREE.Mesh(doorGeo, doorMat);
      backDoor.rotation.y = -Math.PI / 2;
      backDoor.position.set(ROOM.w / 2 - 0.03, 1.05, backZ);
      this.world.add(backDoor);
      const backFrame = new THREE.LineSegments(
        new THREE.EdgesGeometry(new THREE.PlaneGeometry(1.2, 2.24)),
        new THREE.LineBasicMaterial({ color: 0x94a3b8, transparent: true, opacity: 0.5 })
      );
      backFrame.rotation.y = -Math.PI / 2;
      backFrame.position.set(ROOM.w / 2 - 0.02, 1.06, backZ);
      this.world.add(backFrame);

      /* 右侧墙靠前的一段按照片实景布置：绿门、白色双玻璃门文件柜、公告框、
         高处白框窗、墙上小监控、靠墙网络设备桌；门口两盆绿植 */
      const wallX = ROOM.w / 2;
      const sageMat = new THREE.MeshStandardMaterial({ color: 0xb9c3a5, roughness: 0.82 });
      const cabinetMat = new THREE.MeshStandardMaterial({ color: 0xe9e9e4, roughness: 0.62 });
      const frameMat = new THREE.MeshStandardMaterial({ color: 0xeff0ed, roughness: 0.55 });

      // 绿门（开在右墙靠前的位置）
      const doorZ = -4.4;
      const sideDoor = new THREE.Mesh(new THREE.PlaneGeometry(1.0, 2.05), sageMat);
      sideDoor.rotation.y = -Math.PI / 2;
      sideDoor.position.set(wallX - 0.03, 1.03, doorZ);
      this.world.add(sideDoor);
      const doorFrame = new THREE.LineSegments(
        new THREE.EdgesGeometry(new THREE.PlaneGeometry(1.14, 2.18)),
        new THREE.LineBasicMaterial({ color: 0xc9cdd2, transparent: true, opacity: 0.65 })
      );
      doorFrame.rotation.y = -Math.PI / 2;
      doorFrame.position.set(wallX - 0.02, 1.04, doorZ);
      this.world.add(doorFrame);
      const doorGlass = new THREE.Mesh(new THREE.PlaneGeometry(0.46, 0.46), glassMat);
      doorGlass.rotation.y = -Math.PI / 2;
      doorGlass.position.set(wallX - 0.04, 1.62, doorZ);
      this.world.add(doorGlass);
      const doorWin = new THREE.Mesh(new THREE.PlaneGeometry(1.55, 0.5), glassMat);
      doorWin.rotation.y = -Math.PI / 2;
      doorWin.position.set(wallX - 0.03, 2.62, doorZ);
      this.world.add(doorWin);
      const doorWinFrame = new THREE.LineSegments(
        new THREE.EdgesGeometry(new THREE.PlaneGeometry(1.68, 0.6)),
        new THREE.LineBasicMaterial({ color: 0xf1f2ef, transparent: true, opacity: 0.85 })
      );
      doorWinFrame.rotation.y = -Math.PI / 2;
      doorWinFrame.position.set(wallX - 0.04, 2.62, doorZ);
      this.world.add(doorWinFrame);
      const handle = new THREE.Mesh(
        new THREE.BoxGeometry(0.04, 0.05, 0.26),
        new THREE.MeshStandardMaterial({ color: 0x9aa0a6, metalness: 0.7, roughness: 0.35 })
      );
      handle.position.set(wallX - 0.07, 1.02, doorZ + 0.42);
      this.world.add(handle);

      // 白色双玻璃门文件柜（门后侧靠里一点）
      const cabinetZ = -3.2;
      const cabinet = new THREE.Mesh(new THREE.BoxGeometry(0.4, 2.0, 0.92), cabinetMat);
      cabinet.position.set(wallX - 0.22, 1.0, cabinetZ);
      this.world.add(cabinet);
      for (const dz of [-0.22, 0.22]) {
        const pane = new THREE.Mesh(new THREE.PlaneGeometry(0.38, 1.1), glassMat);
        pane.rotation.y = -Math.PI / 2;
        pane.position.set(wallX - 0.43, 1.45, cabinetZ + dz);
        this.world.add(pane);
        for (const dy of [-0.32, 0.32]) {
          const lock = new THREE.Mesh(
            new THREE.BoxGeometry(0.03, 0.08, 0.05),
            new THREE.MeshStandardMaterial({ color: 0xb7bcc2, metalness: 0.6, roughness: 0.4 })
          );
          lock.position.set(wallX - 0.45, 1.0 + dy, cabinetZ + dz);
          this.world.add(lock);
        }
      }

      // 门另一侧（靠教室前方）墙上的白色公告框
      const notice = new THREE.Mesh(
        new THREE.PlaneGeometry(0.62, 0.44),
        new THREE.MeshStandardMaterial({ color: 0xf3f1e6, roughness: 0.8 })
      );
      notice.rotation.y = -Math.PI / 2;
      notice.position.set(wallX - 0.03, 1.62, -5.35);
      this.world.add(notice);
      const noticeEdge = new THREE.LineSegments(
        new THREE.EdgesGeometry(new THREE.PlaneGeometry(0.66, 0.48)),
        new THREE.LineBasicMaterial({ color: 0xc8c4b6, transparent: true, opacity: 0.7 })
      );
      noticeEdge.rotation.y = -Math.PI / 2;
      noticeEdge.position.set(wallX - 0.04, 1.62, -5.35);
      this.world.add(noticeEdge);

      // 文件柜后上方的高窗
      const winZ = -1.15;
      const win = new THREE.Mesh(new THREE.PlaneGeometry(1.85, 0.9), glassMat);
      win.rotation.y = -Math.PI / 2;
      win.position.set(wallX - 0.04, 2.3, winZ);
      this.world.add(win);
      const winFrame = new THREE.LineSegments(
        new THREE.EdgesGeometry(new THREE.PlaneGeometry(1.98, 1.0)),
        new THREE.LineBasicMaterial({ color: 0xf2f3f0, transparent: true, opacity: 0.9 })
      );
      winFrame.rotation.y = -Math.PI / 2;
      winFrame.position.set(wallX - 0.05, 2.3, winZ);
      this.world.add(winFrame);
      const winBar = new THREE.Mesh(new THREE.BoxGeometry(0.045, 0.9, 0.04), frameMat);
      winBar.position.set(wallX - 0.07, 2.3, winZ);
      this.world.add(winBar);

      // 墙上的白色小监控（朝教室内部）
      const camBox = new THREE.Mesh(
        new THREE.BoxGeometry(0.16, 0.11, 0.16),
        new THREE.MeshStandardMaterial({ color: 0xf0f1ee, roughness: 0.5 })
      );
      camBox.position.set(wallX - 0.12, 2.86, -1.95);
      this.world.add(camBox);
      const camLens = new THREE.Mesh(
        new THREE.CylinderGeometry(0.035, 0.045, 0.06, 10),
        new THREE.MeshStandardMaterial({ color: 0x10151c, roughness: 0.3 })
      );
      camLens.rotation.z = Math.PI / 2;
      camLens.position.set(wallX - 0.21, 2.86, -1.95);
      this.world.add(camLens);

      // 靠右墙的网络设备桌（白色柜子旁边那张）：桌面加宽加长一点
      const gearZ = -1.95;
      const gearTable = new THREE.Mesh(
        new THREE.BoxGeometry(0.95, 0.05, 1.6),
        new THREE.MeshStandardMaterial({ color: 0xdfe1e3, roughness: 0.6 })
      );
      gearTable.position.set(wallX - 0.5, 0.74, gearZ);
      this.world.add(gearTable);
      for (const dx of [-0.4, 0.4]) {
        for (const dz of [-0.71, 0.71]) {
          const leg = new THREE.Mesh(new THREE.BoxGeometry(0.05, 0.72, 0.05), metal);
          leg.position.set(wallX - 0.5 + dx, 0.36, gearZ + dz);
          this.world.add(leg);
        }
      }
      const gearMon = new THREE.Mesh(new THREE.BoxGeometry(0.04, 0.36, 0.56), screenMat);
      gearMon.position.set(wallX - 0.18, 1.02, gearZ - 0.32);
      this.world.add(gearMon);
      const gearStand = new THREE.Mesh(new THREE.BoxGeometry(0.06, 0.2, 0.06), metal);
      gearStand.position.set(wallX - 0.18, 0.87, gearZ - 0.3);
      this.world.add(gearStand);
      const router = new THREE.Mesh(
        new THREE.BoxGeometry(0.24, 0.05, 0.18),
        new THREE.MeshStandardMaterial({ color: 0xf2f3f1, roughness: 0.5 })
      );
      router.position.set(wallX - 0.5, 0.79, gearZ + 0.62);
      this.world.add(router);
      const switchBox = new THREE.Mesh(new THREE.BoxGeometry(0.3, 0.06, 0.2), metal);
      switchBox.position.set(wallX - 0.38, 0.8, gearZ + 0.45);
      this.world.add(switchBox);
      const cablePts = [];
      for (let i = 0; i < 4; i += 1) {
        cablePts.push(
          wallX - 0.5, 0.79, gearZ + 0.62 + i * 0.05,
          wallX - 0.2, 0.76, gearZ - 0.05 + i * 0.05
        );
      }
      const cableGeo = new THREE.BufferGeometry();
      cableGeo.setAttribute('position', new THREE.Float32BufferAttribute(cablePts, 3));
      this.world.add(new THREE.LineSegments(
        cableGeo, new THREE.LineBasicMaterial({ color: 0x2a2f36 })
      ));
      const boxMat = new THREE.MeshStandardMaterial({ color: 0xb08a5e, roughness: 0.9 });
      const boxA = new THREE.Mesh(new THREE.BoxGeometry(0.5, 0.4, 0.42), boxMat);
      boxA.position.set(wallX - 0.5, 0.2, gearZ + 0.55);
      this.world.add(boxA);
      const boxB = new THREE.Mesh(new THREE.BoxGeometry(0.42, 0.34, 0.36), boxMat);
      boxB.position.set(wallX - 0.52, 0.17, gearZ - 0.25);
      this.world.add(boxB);
      const miniFan = new THREE.Mesh(
        new THREE.CylinderGeometry(0.12, 0.12, 0.12, 12),
        new THREE.MeshStandardMaterial({ color: 0xf4f4f2, roughness: 0.6 })
      );
      miniFan.position.set(wallX - 0.55, 0.83, gearZ + 0.35);
      this.world.add(miniFan);

      // 右墙前角的两盆黑盆绿植（照片里靠近黑板/门的一侧）
      const potMat = new THREE.MeshStandardMaterial({ color: 0x22232a, roughness: 0.6 });
      const leafMat = new THREE.MeshStandardMaterial({ color: 0x2f6b3e, roughness: 0.8 });
      const plantAt = (x, z, scale) => {
        const pot = new THREE.Mesh(new THREE.CylinderGeometry(0.2, 0.15, 0.55, 12), potMat);
        pot.position.set(x, 0.27 * scale, z);
        pot.scale.setScalar(scale);
        this.world.add(pot);
        const stem = new THREE.Mesh(new THREE.CylinderGeometry(0.025, 0.03, 1.0, 8), leafMat);
        stem.position.set(x, 0.55 + 0.5 * scale, z);
        this.world.add(stem);
        for (let i = 0; i < 6; i += 1) {
          const a = (i / 6) * Math.PI * 2;
          const leaf = new THREE.Mesh(new THREE.SphereGeometry(0.17, 10, 8), leafMat);
          leaf.scale.set(0.45, 1.35, 0.28);
          leaf.position.set(
            x + Math.cos(a) * 0.2 * scale,
            (0.95 + (i % 3) * 0.2) * scale,
            z + Math.sin(a) * 0.2 * scale
          );
          leaf.rotation.z = Math.cos(a) * 0.55;
          leaf.rotation.x = Math.sin(a) * 0.55;
          this.world.add(leaf);
        }
      };
      plantAt(5.55, -5.75, 1.0);
      plantAt(5.9, -6.05, 0.76);

      // 三排桌子，每排左两张、中两张、右一张；座位数按现场：第一排左 3 人、中 2 人，
      // 右侧是大桌子（不坐人）；第二、三排左 2 人、中 2 人、右 1 人，合计 15 个座位
      const legGeo = new THREE.BoxGeometry(0.05, 0.72, 0.05);
      const monGeo = new THREE.BoxGeometry(0.5, 0.33, 0.05);
      const standGeo = new THREE.BoxGeometry(0.06, 0.17, 0.06);
      const keyGeo = new THREE.BoxGeometry(0.36, 0.03, 0.12);
      const seatGeo = new THREE.BoxGeometry(0.44, 0.05, 0.44);
      const backGeo = new THREE.BoxGeometry(0.44, 0.42, 0.05);
      const poleGeo = new THREE.CylinderGeometry(0.03, 0.03, 0.3, 8);
      const bigMat = new THREE.MeshStandardMaterial({ color: 0xd7d9dc, roughness: 0.7 });
      const desks = [];
      const addRow = (z, left, mid, right) => {
        desks.push({ x: -4.5, z, w: 1.15, seats: left[0] });
        desks.push({ x: -3.3, z, w: 1.15, seats: left[1] });
        desks.push({ x: -0.6, z, w: 1.15, seats: mid[0] });
        desks.push({ x: 0.6, z, w: 1.15, seats: mid[1] });
        if (right) desks.push({ ...right, z });
      };
      // 右侧那排靠墙放：白色大桌不要，只保留第二、三排的两张桌子和坐着的人
      addRow(-3.3, [2, 1], [1, 1], null);
      addRow(-0.7, [1, 1], [1, 1], { x: 5.55, w: 1.4, seats: 1 });
      addRow(2.3, [1, 1], [1, 1], { x: 5.55, w: 1.4, seats: 1 });

      this.seats = [];
      for (const dsk of desks) {
        const depth = dsk.d || 0.68;
        const top = new THREE.Mesh(new THREE.BoxGeometry(dsk.w, 0.05, depth), dsk.big ? bigMat : wood);
        top.position.set(dsk.x, 0.74, dsk.z);
        this.world.add(top);
        for (const dx of [-dsk.w / 2 + 0.07, dsk.w / 2 - 0.07]) {
          for (const dz of [-depth / 2 + 0.05, depth / 2 - 0.05]) {
            const leg = new THREE.Mesh(legGeo, metal);
            leg.position.set(dsk.x + dx, 0.36, dsk.z + dz);
            this.world.add(leg);
          }
        }
        if (!dsk.seats) continue; // 大桌子不坐人，只摆桌面
        const offs = dsk.seats === 2 ? [-0.28, 0.28] : [0];
        for (const o of offs) {
          const sx = dsk.x + o;
          const mon = new THREE.Mesh(monGeo, screenMat);
          mon.position.set(sx, 1.03, dsk.z - depth / 2 + 0.12);
          mon.rotation.x = -0.08;
          this.world.add(mon);
          const stand = new THREE.Mesh(standGeo, metal);
          stand.position.set(sx, 0.85, dsk.z - depth / 2 + 0.12);
          this.world.add(stand);
          const kb = new THREE.Mesh(keyGeo, metal);
          kb.position.set(sx, 0.78, dsk.z + depth / 2 - 0.2);
          this.world.add(kb);
          const cz = dsk.z + depth / 2 + 0.3;
          const seat = new THREE.Mesh(seatGeo, seatMat);
          seat.position.set(sx, 0.46, cz);
          this.world.add(seat);
          const back = new THREE.Mesh(backGeo, seatMat);
          back.position.set(sx, 0.68, cz + 0.2);
          this.world.add(back);
          const pole = new THREE.Mesh(poleGeo, metal);
          pole.position.set(sx, 0.3, cz);
          this.world.add(pole);
          this.seats.push({ x: sx, z: cz });
        }
      }

      // 左墙两扇窗（中间那扇换成空调），右墙留给前后两扇门
      const leftWinZ = [-3.3, 3.3];
      for (const z of leftWinZ) {
        const win = new THREE.Mesh(new THREE.PlaneGeometry(1.8, 1.45), glassMat);
        win.rotation.y = Math.PI / 2;
        win.position.set(-ROOM.w / 2 + 0.02, 1.78, z);
        this.world.add(win);
      }

      // 每扇窗两侧的银色窗帘 + 右墙上的空调
      const curtainMat = new THREE.MeshStandardMaterial({ color: 0xcfd6de, roughness: 0.95 });
      for (const z of leftWinZ) {
        for (const dz of [-1.15, 1.15]) {
          const cur = new THREE.Mesh(new THREE.PlaneGeometry(0.36, 1.9), curtainMat);
          cur.rotation.y = Math.PI / 2;
          cur.position.set(-ROOM.w / 2 + 0.07, 1.45, z + dz);
          this.world.add(cur);
        }
      }
      // 右墙中间隔开一段加一扇高窗，样式和左边文件柜上方那扇一样
      const rightWinZ = 1.7;
      const rightWin = new THREE.Mesh(new THREE.PlaneGeometry(1.85, 0.9), glassMat);
      rightWin.rotation.y = -Math.PI / 2;
      rightWin.position.set(ROOM.w / 2 - 0.04, 2.3, rightWinZ);
      this.world.add(rightWin);
      const rightWinFrame = new THREE.LineSegments(
        new THREE.EdgesGeometry(new THREE.PlaneGeometry(1.98, 1.0)),
        new THREE.LineBasicMaterial({ color: 0xf2f3f0, transparent: true, opacity: 0.9 })
      );
      rightWinFrame.rotation.y = -Math.PI / 2;
      rightWinFrame.position.set(ROOM.w / 2 - 0.05, 2.3, rightWinZ);
      this.world.add(rightWinFrame);
      const rightWinBar = new THREE.Mesh(new THREE.BoxGeometry(0.045, 0.9, 0.04), frameMat);
      rightWinBar.position.set(ROOM.w / 2 - 0.07, 2.3, rightWinZ);
      this.world.add(rightWinBar);

      // 这扇窗右下角的小监控（镜头朝房间内）
      const winCamMount = new THREE.Mesh(new THREE.BoxGeometry(0.16, 0.11, 0.16), camShell);
      winCamMount.position.set(ROOM.w / 2 - 0.12, 1.74, rightWinZ - 0.86);
      this.world.add(winCamMount);
      const winCamBody = new THREE.Mesh(new THREE.BoxGeometry(0.15, 0.11, 0.16), camShell);
      winCamBody.position.set(ROOM.w / 2 - 0.16, 1.68, rightWinZ - 0.86);
      this.world.add(winCamBody);
      const winCamLens = new THREE.Mesh(
        new THREE.CylinderGeometry(0.035, 0.045, 0.06, 10),
        new THREE.MeshStandardMaterial({ color: 0x10151c, roughness: 0.3 })
      );
      winCamLens.rotation.z = Math.PI / 2;
      winCamLens.position.set(ROOM.w / 2 - 0.25, 1.68, rightWinZ - 0.86);
      this.world.add(winCamLens);

      // 左墙中间换成壁挂空调，空调上方再挂一个小摄像头
      const leftAc = new THREE.Mesh(
        new THREE.BoxGeometry(0.26, 0.32, 0.95),
        new THREE.MeshStandardMaterial({ color: 0xe8eaec, roughness: 0.7 })
      );
      leftAc.position.set(-ROOM.w / 2 + 0.16, 2.55, 0);
      this.world.add(leftAc);
      const leftAcVent = new THREE.Mesh(new THREE.BoxGeometry(0.02, 0.09, 0.8), metal);
      leftAcVent.position.set(-ROOM.w / 2 + 0.29, 2.45, 0);
      this.world.add(leftAcVent);
      const leftAcLed = new THREE.Mesh(new THREE.BoxGeometry(0.02, 0.03, 0.07), screenMat);
      leftAcLed.position.set(-ROOM.w / 2 + 0.29, 2.66, 0.3);
      this.world.add(leftAcLed);

      const leftCamMount = new THREE.Mesh(new THREE.BoxGeometry(0.1, 0.1, 0.14), camShell);
      leftCamMount.position.set(-ROOM.w / 2 + 0.05, 2.96, 0);
      this.world.add(leftCamMount);
      const leftCamBody = new THREE.Mesh(new THREE.BoxGeometry(0.16, 0.16, 0.3), camShell);
      leftCamBody.position.set(-ROOM.w / 2 + 0.16, 2.93, 0);
      this.world.add(leftCamBody);
      const leftCamLens = new THREE.Mesh(new THREE.CylinderGeometry(0.05, 0.05, 0.04, 12), boardCamLens);
      leftCamLens.rotation.z = Math.PI / 2;
      leftCamLens.position.set(-ROOM.w / 2 + 0.25, 2.93, 0);
      this.world.add(leftCamLens);

      // 顶部灯管 + 吊扇（后排空间加大后补一组灯）
      for (const z of [-3.6, 0, 3.6, 5.6]) {
        const lamp = new THREE.Mesh(new THREE.BoxGeometry(4.4, 0.07, 0.18), lampMat);
        lamp.position.set(0, ROOM.h - 0.12, z);
        this.world.add(lamp);
      }
      for (const fx of [-3.4, 3.4]) {
        const fan = new THREE.Group();
        const hub = new THREE.Mesh(new THREE.CylinderGeometry(0.1, 0.1, 0.09, 10), metal);
        fan.add(hub);
        for (let i = 0; i < 4; i += 1) {
          const blade = new THREE.Mesh(new THREE.BoxGeometry(0.95, 0.03, 0.16), seatMat);
          blade.position.set(Math.cos((i * Math.PI) / 2) * 0.5, -0.05, Math.sin((i * Math.PI) / 2) * 0.5);
          blade.rotation.y = (-i * Math.PI) / 2;
          fan.add(blade);
        }
        fan.position.set(fx, ROOM.h - 0.4, 2.2);
        this.world.add(fan);
        this.fans.push(fan);
      }
    }

    /* 坐姿小人：大腿向前伸、小腿垂下、手搭在腿上，正好坐在椅子上 */
    _makeSeatedPerson(sleeping) {
      const group = new THREE.Group();
      const g = this.geo;
      const cloth = new THREE.MeshStandardMaterial({
        color: sleeping ? RED : HOODIE,
        emissive: sleeping ? new THREE.Color(0x551111) : new THREE.Color(0x000000),
        roughness: 0.82,
      });
      for (const s of [-1, 1]) {
        const thigh = new THREE.Mesh(g.thigh, this.mat.pants);
        thigh.position.set(s * 0.085, 0.5, -0.12);
        group.add(thigh);
        const calf = new THREE.Mesh(g.calf, this.mat.pants);
        calf.position.set(s * 0.085, 0.28, -0.28);
        group.add(calf);
        const shoe = new THREE.Mesh(g.shoe, this.mat.shoe);
        shoe.position.set(s * 0.085, 0.045, -0.32);
        group.add(shoe);
      }
      const torso = new THREE.Mesh(g.torso, cloth);
      torso.position.y = 0.8;
      group.add(torso);
      const hood = new THREE.Mesh(g.hood, cloth);
      hood.position.set(0, 0.99, 0.04);
      hood.rotation.x = Math.PI;
      group.add(hood);
      for (const s of [-1, 1]) {
        const arm = new THREE.Mesh(g.arm, cloth);
        arm.position.set(s * 0.195, 0.84, -0.1);
        arm.rotation.x = -1.1;
        group.add(arm);
        const hand = new THREE.Mesh(g.hand, this.mat.skin);
        hand.position.set(s * 0.195, 0.68, -0.28);
        group.add(hand);
      }
      const head = new THREE.Mesh(g.head, this.mat.skin);
      head.position.y = 1.19;
      group.add(head);
      const hair = new THREE.Mesh(g.hair, this.mat.hair);
      hair.position.y = 1.215;
      group.add(hair);
      for (const s of [-1, 1]) {
        const eye = new THREE.Mesh(g.eye, this.mat.eye);
        eye.position.set(s * 0.042, 1.205, -0.104);
        group.add(eye);
      }
      const ring = new THREE.Mesh(
        g.ring,
        new THREE.MeshBasicMaterial({
          color: sleeping ? RED : GREEN,
          transparent: true,
          opacity: 0.4,
          side: THREE.DoubleSide,
        })
      );
      ring.rotation.x = -Math.PI / 2;
      ring.position.y = 0.015;
      group.add(ring);
      group.userData.mat = cloth;
      group.userData.ringMat = ring.material;
      return group;
    }

    /* ---------- 数据 ---------- */
    sync(now) {
      const player = players.get(this.camId);
      const d = player && player.detect;
      const fresh = !!(d && d.enabled !== false && now - (player.detectAt || 0) < 4500);
      // 场景固定放 15 个小人：检测多时优先保留画面里最大（离镜头最近）的 15 个人
      const raw = fresh ? (d.persons || (d.person ? [d.person] : [])) : [];
      // 后端人体框是像素坐标，先按检测帧尺寸归一化再映射到房间
      const DW = (d && d.width) || 1;
      const DH = (d && d.height) || 1;

      // 先算出每个人的落点和稳定身份，再决定场景里放哪 15 个
      const entries = [];
      raw.forEach((p) => {
        if (!Array.isArray(p.box) || p.box.length !== 4) return;
        const b = Array.isArray(p.box_smooth) && p.box_smooth.length === 4 ? p.box_smooth : p.box;
        const nx = ((b[0] + b[2]) / 2) / DW;
        const nw = (b[2] - b[0]) / DW;
        const nh = Math.max((b[3] - b[1]) / DH, 0.02);
        const ny2 = b[3] / DH;
        // 画面坐标 -> 房间坐标：贴边留 0.45 米余量，避免人站在墙里
        const x = clamp((nx - 0.5) * (ROOM.w - 0.9), -ROOM.w / 2 + 0.45, ROOM.w / 2 - 0.45);
        const z = clamp(-ROOM.d / 2 + 0.45 + ny2 * (ROOM.d - 0.9), -ROOM.d / 2 + 0.45, ROOM.d / 2 - 0.45);
        entries.push({
          key: p.track != null ? `t${p.track}` : '',
          p,
          x,
          z,
          area: (b[2] - b[0]) * (b[3] - b[1]),
          wide: clamp(nw / nh / 0.38, 0.85, 1.35),
        });
      });

      // 超过 15 个时，按离镜头近（框大）的取前 15 个
      const cand = entries
        .slice()
        .sort((a, b) => b.area - a.area)
        .slice(0, MAX_PEOPLE)
        .map((e) => ({ key: e.key, p: e.p, x: e.x, z: e.z, h: 1.63, wide: e.wide }));

      // 就近分配座位：一个人只坐一把椅子，一把椅子也只坐一个人
      const seatOf = new Map();
      const taken = new Set();
      // 先沿用上一帧的座位：桌椅没变、人也没走远就不换座，避免整排人来回跳
      cand.forEach((c, ci) => {
        const it = this.people.get(c.key);
        if (!it || it.seat == null) return;
        const si = it.seat;
        if (si >= this.seats.length || taken.has(si)) return;
        const dist = Math.hypot(c.x - this.seats[si].x, c.z - this.seats[si].z);
        // 只要人还在这把椅子的附近，就一直坐这把，不因为检测框轻微抖动而换座
        if (dist < 4.0) {
          seatOf.set(ci, si);
          taken.add(si);
        }
      });
      const pairs = [];
      cand.forEach((c, ci) => {
        this.seats.forEach((s, si) => {
          const dist = Math.hypot(c.x - s.x, c.z - s.z);
          if (dist < 2.2) pairs.push({ ci, si, dist });
        });
      });
      pairs.sort((a, b) => a.dist - b.dist);
      for (const pr of pairs) {
        if (seatOf.has(pr.ci) || taken.has(pr.si)) continue;
        seatOf.set(pr.ci, pr.si);
        taken.add(pr.si);
      }
      // 还没座位的人只坐附近 2.2m 内的空椅子；太远的宁可站着，
      // 否则会在相邻几排之间来回"瞬移"换座
      cand.forEach((c, ci) => {
        if (seatOf.has(ci)) return;
        let best = -1;
        let bestD = 2.2;
        this.seats.forEach((s, si) => {
          if (taken.has(si)) return;
          const dist = Math.hypot(c.x - s.x, c.z - s.z);
          if (dist < bestD) {
            bestD = dist;
            best = si;
          }
        });
        if (best >= 0) {
          seatOf.set(ci, best);
          taken.add(best);
        }
      });

      // 每个座位固定一个小人：只按座位建一次模型，之后不再换位、不再重建；
      // 检测结果只用来把这把椅子上的人标成睡岗（红），不影响位置
      const seatSleep = new Map();
      cand.forEach((c, ci) => {
        const si = seatOf.get(ci);
        if (si === undefined || seatSleep.has(si)) return;
        seatSleep.set(si, !!(c.p.sleeping && c.p.in_roi !== false));
      });
      this.seats.forEach((s, si) => {
        const key = `seat-${si}`;
        let item = this.people.get(key);
        if (!item) {
          const sleeping = seatSleep.get(si) === true;
          const group = this._makeSeatedPerson(sleeping);
          group.position.set(s.x, 0, s.z);
          this.world.add(group);
          item = {
            group,
            seated: true,
            seat: si,
            target: new THREE.Vector3(s.x, 0, s.z),
            h: MODEL_H,
            wide: 1.0,
            seen: now,
            sleeping,
            wantSleep: sleeping,
            sleepAt: now,
          };
          this.people.set(key, item);
        }
        item.seen = now;
        item.seat = si;
        item.target.set(s.x, 0, s.z);

        const sleeping = seatSleep.get(si) === true;
        // 睡岗要连续成立一会儿才落色，检测单帧抖动时不至于红绿乱闪
        if (sleeping !== item.wantSleep) {
          item.wantSleep = sleeping;
          item.sleepAt = now;
        }
        if (item.sleeping !== item.wantSleep && now - (item.sleepAt || 0) > SLEEP_HOLD_MS) {
          item.sleeping = item.wantSleep;
          // 正常时卫衣保持参考图的浅灰白，睡岗把衣服染红，脚下光环同步变色
          item.group.userData.mat.color.setHex(item.sleeping ? RED : HOODIE);
          item.group.userData.mat.emissive.setHex(item.sleeping ? 0x551111 : 0x000000);
          if (item.group.userData.ringMat) {
            item.group.userData.ringMat.color.setHex(item.sleeping ? RED : GREEN);
          }
        }
      });

      // 旧版本按检测 track 建的人物已经用不到，清掉，避免出现重复或走动的小人
      for (const [key, item] of this.people) {
        if (!key.startsWith('seat-')) {
          this._dropItem(item);
          this.people.delete(key);
        }
      }
    }

    _dropItem(item) {
      this.world.remove(item.group);
      item.group.userData.mat.dispose();
      if (item.group.userData.ringMat) item.group.userData.ringMat.dispose();
    }

    clearPeople() {
      for (const item of this.people.values()) this._dropItem(item);
      this.people.clear();
    }

    /* ---------- 渲染 ---------- */
    resize() {
      if (panel.hidden) return;
      const box = stage.getBoundingClientRect();
      const w = Math.max(120, Math.round(box.width));
      const h = Math.max(120, Math.round(box.height));
      this.renderer.setSize(w, h, false);
      this.camera.aspect = w / h;
      this.camera.updateProjectionMatrix();
    }

    _applyCamera() {
      const flat = Math.cos(this.pitch) * this.dist;
      this.camera.position.set(
        Math.sin(this.yaw) * flat,
        Math.sin(this.pitch) * this.dist + 0.9,
        Math.cos(this.yaw) * flat
      );
      this.camera.lookAt(0, 1.0, 0);
    }

    _frame(t) {
      if (!this.open) return;
      this.raf = requestAnimationFrame(this._frame);
      const dt = Math.min(0.1, (t - (this.lastT || t)) / 1000);
      this.lastT = t;
      this.sync(performance.now());

      const a = 1 - Math.exp(-dt * 9);
      for (const item of this.people.values()) {
        item.group.position.lerp(item.target, a);
        const s = (item.h || 1.7) / MODEL_H;
        const sx = s * (item.wide || 1);
        item.group.scale.x += (sx - item.group.scale.x) * a;
        item.group.scale.z = item.group.scale.x;
        item.group.scale.y += (s - item.group.scale.y) * a;
      }
      // 吊扇慢转
      for (const fan of this.fans) fan.rotation.y += dt * 2.4;

      if (t - this.lastInfo > 500) {
        this.lastInfo = t;
        this.updateInfo();
      }
      this._applyCamera();
      this.renderer.render(this.scene, this.camera);
    }

    updateInfo() {
      const player = players.get(this.camId);
      if (!player) {
        infoEl.textContent = '等待摄像头数据…';
        return;
      }
      const d = player.detect;
      // 显示真正画在场景里的数量（上限 15），而不是后端检测到的总数
      const n = this.people.size;
      const state = d && d.enabled === false
        ? '检测不可用'
        : player.wasOnline ? '在线' : '未连接';
      infoEl.textContent = `${player.camera.name}（${this.camId}）· ${state} · 场景中 ${n} 人 · 拖动旋转 / 滚轮缩放`;
    }

    /* ---------- 交互 ---------- */
    bindControls() {
      let drag = null;
      canvas.addEventListener('pointerdown', (e) => {
        drag = { x: e.clientX, y: e.clientY };
        canvas.setPointerCapture(e.pointerId);
        canvas.classList.add('dragging');
      });
      canvas.addEventListener('pointermove', (e) => {
        if (!drag) return;
        this.yaw -= (e.clientX - drag.x) * 0.006;
        this.pitch = clamp(this.pitch + (e.clientY - drag.y) * 0.004, 0.12, 1.25);
        drag = { x: e.clientX, y: e.clientY };
      });
      const end = (e) => {
        drag = null;
        canvas.classList.remove('dragging');
        try {
          canvas.releasePointerCapture(e.pointerId);
        } catch (_) {
          /* noop */
        }
      };
      canvas.addEventListener('pointerup', end);
      canvas.addEventListener('pointercancel', end);
      canvas.addEventListener(
        'wheel',
        (e) => {
          e.preventDefault();
          this.dist = clamp(this.dist + e.deltaY * 0.012, 7, 26);
        },
        { passive: false }
      );
      canvas.addEventListener('dblclick', () => {
        this.yaw = 0.34;
        this.pitch = 0.46;
        this.dist = 19.6;
      });
    }

    buildCamBar() {
      camBar.replaceChildren();
      players.forEach((p, id) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.dataset.cam = id;
        btn.textContent = p.camera.name || id;
        btn.title = `${p.camera.name || ''} ${id}`.trim();
        btn.addEventListener('click', () => this.select(id));
        camBar.appendChild(btn);
      });
      if (!players.has(this.camId)) {
        let first = '';
        players.forEach((p, id) => {
          if (!first && p.wasOnline) first = id;
        });
        if (!first) first = players.keys().next().value || '';
        this.camId = first;
      }
      this.markActive();
    }

    markActive() {
      camBar.querySelectorAll('button').forEach((b) => {
        b.classList.toggle('active', b.dataset.cam === this.camId);
      });
    }

    select(id) {
      if (id === this.camId) return;
      this.camId = id;
      this.clearPeople();
      this.markActive();
    }

    openView() {
      panel.hidden = false;
      this.open = true;
      this.buildCamBar();
      this.lastT = 0;
      requestAnimationFrame(() => this.resize());
      cancelAnimationFrame(this.raf);
      this.raf = requestAnimationFrame(this._frame);
    }

    closeView() {
      panel.hidden = true;
      this.open = false;
      cancelAnimationFrame(this.raf);
      this.clearPeople();
    }
  }

  const twin = new Twin3D();

  toggleBtn.addEventListener('click', () => {
    if (panel.hidden) twin.openView();
    else twin.closeView();
  });
  closeBtn.addEventListener('click', () => twin.closeView());
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !panel.hidden) twin.closeView();
  });
})();
