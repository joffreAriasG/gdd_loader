/* ============================================================================
   Conceptos por fuente oficial (GDD-09)
   Base: DGODELIVERY   Fecha: 2026-12-02   gdd_loader: 0.18.0 (lo necesita)

   Pedido del usuario (2026-12-02): cada dominio registra sus "conceptos" en la
   hoja Investigacion (clasificacion = Concepto) y cada fuente oficial de
   MetadataTecnica se marca con 0..N conceptos de su dominio (una columna por
   concepto, con X o -), sin duplicar la fila de la fuente. En gdd se necesita
   una tabla N:M fuente oficial <-> concepto.

   Objetos:
     - gdd.cat_clasificacion_investigacion: valor nuevo 'Concepto' (solo si no
       existe; el id lo asigna la IDENTITY de cada base, el loader resuelve por
       texto).
     - staging.metadata_tecnica_concepto: una fila por cada X de la matriz de
       conceptos (formato largo). Mismos tipos y anchos que
       staging.metadata_tecnica; concepto = ancho de gdd.investigacion.nombre.
     - gdd.atributo_fuente_oficial_concepto: tabla N:M con baja logica.
         FK id_fuente_oficial -> gdd.atributo_fuente_oficial(id)
         FK id_investigacion  -> gdd.investigacion(id)
         uq_afo_concepto_activo: UNICO filtrado (id_fuente_oficial,
         id_investigacion) WHERE activo = 1.
         ix_afo_concepto_investigacion (id_investigacion, activo).

   Pasos:
     0. Verificaciones (solo lectura).
     1. Respaldo: gdd.cat_clasificacion_investigacion_bkp_20261202 (es la unica
        tabla existente que recibe una fila; las demas son nuevas).
     2. Cambios en UNA transaccion, con verificacion antes del COMMIT
        (si algo no cuadra, ROLLBACK y no queda nada a medias).
     3. Resultado (solo lectura).

   Idempotente: cada paso verifica antes de actuar; correrlo de nuevo no
   cambia nada. Compatible con SQL Server 2008 o superior (sin CREATE OR
   ALTER; indice filtrado disponible desde 2008). Ejecutar con "detener en
   error" (o paso a paso).

   Orden de despliegue: PRIMERO este script (en pruebas y en produccion) y
   DESPUES gdd_loader 0.18.0. gdd_loader 0.17.x sigue funcionando con estos
   objetos (no los usa), pero no puede cargar una hoja Investigacion con
   clasificacion 'Concepto' hasta que el valor exista.

   Rollback: 20261202_rollback_conceptos_fuente_oficial.sql (respalda los
   vinculos y quita las dos tablas nuevas; el valor 'Concepto' del catalogo
   se conserva). Antes, volver gdd_loader a 0.17.x.
   ========================================================================== */
SET NOCOUNT ON;
SET XACT_ABORT ON;
SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

/* ---------- PASO 0: verificaciones (solo lectura) ------------------------- */
SELECT @@SERVERNAME AS servidor, DB_NAME() AS base_datos, SUSER_SNAME() AS usuario;

SELECT CASE WHEN EXISTS (SELECT 1 FROM gdd.cat_clasificacion_investigacion
                         WHERE nombre_clasificacion = 'Concepto') THEN 'SI' ELSE 'NO' END AS concepto_ya_existe,
       CASE WHEN OBJECT_ID('staging.metadata_tecnica_concepto', 'U') IS NULL THEN 'NO' ELSE 'SI' END AS staging_ya_existe,
       CASE WHEN OBJECT_ID('gdd.atributo_fuente_oficial_concepto', 'U') IS NULL THEN 'NO' ELSE 'SI' END AS tabla_nm_ya_existe;
GO

IF OBJECT_ID('gdd.cat_clasificacion_investigacion', 'U') IS NULL
   OR OBJECT_ID('gdd.investigacion', 'U') IS NULL
   OR OBJECT_ID('gdd.atributo_fuente_oficial', 'U') IS NULL
   OR OBJECT_ID('staging.metadata_tecnica', 'U') IS NULL
    RAISERROR('Faltan tablas base (cat_clasificacion_investigacion, investigacion, atributo_fuente_oficial o staging.metadata_tecnica). No se aplica nada.', 16, 1);
GO

/* ---------- PASO 1: respaldo ---------------------------------------------- */
IF OBJECT_ID('gdd.cat_clasificacion_investigacion_bkp_20261202', 'U') IS NULL
BEGIN
    SELECT * INTO gdd.cat_clasificacion_investigacion_bkp_20261202 FROM gdd.cat_clasificacion_investigacion;
    PRINT 'Respaldo gdd.cat_clasificacion_investigacion_bkp_20261202: ' + CAST(@@ROWCOUNT AS varchar(20)) + ' filas';
END
ELSE
    PRINT 'Respaldo gdd.cat_clasificacion_investigacion_bkp_20261202 ya existe (no se rehace).';
GO

/* ---------- PASO 2: cambios (una transaccion) ------------------------------
   Las sentencias que usan objetos nuevos van con EXEC: el lote se compila
   antes de que existan.                                                      */
BEGIN TRY
    BEGIN TRANSACTION;

    -- 2.1 Valor 'Concepto' en el catalogo de clasificaciones de Investigacion
    IF NOT EXISTS (SELECT 1 FROM gdd.cat_clasificacion_investigacion WHERE nombre_clasificacion = 'Concepto')
    BEGIN
        INSERT INTO gdd.cat_clasificacion_investigacion (nombre_clasificacion) VALUES ('Concepto');
        PRINT 'Insertado ''Concepto'' en gdd.cat_clasificacion_investigacion.';
    END

    -- 2.2 Staging: una fila por cada X de la matriz de conceptos
    IF OBJECT_ID('staging.metadata_tecnica_concepto', 'U') IS NULL
    BEGIN
        EXEC(N'CREATE TABLE staging.metadata_tecnica_concepto (
                   codigo_dominio_atributo     varchar(20)   COLLATE Latin1_General_CI_AI NULL,
                   formula_calculo             varchar(max)  COLLATE Latin1_General_CI_AI NULL,
                   servidor_fuente_oficial     varchar(255)  COLLATE Latin1_General_CI_AI NULL,
                   base_datos_fuente_oficial   varchar(500)  COLLATE Latin1_General_CI_AI NULL,
                   tabla_fuente_oficial        varchar(255)  COLLATE Latin1_General_CI_AI NULL,
                   nombre_campo_fuente_oficial varchar(1000) COLLATE Latin1_General_CI_AI NULL,
                   concepto                    varchar(500)  COLLATE Latin1_General_CI_AI NULL,
                   id_carga                    bigint NULL
               );');
        PRINT 'Creada staging.metadata_tecnica_concepto.';
    END

    -- 2.3 gdd: tabla N:M fuente oficial <-> concepto (gdd.investigacion)
    IF OBJECT_ID('gdd.atributo_fuente_oficial_concepto', 'U') IS NULL
    BEGIN
        EXEC(N'CREATE TABLE gdd.atributo_fuente_oficial_concepto (
                   id                bigint IDENTITY(1,1) NOT NULL
                                     CONSTRAINT pk_afo_concepto PRIMARY KEY,
                   id_fuente_oficial bigint NOT NULL
                                     CONSTRAINT fk_afo_concepto_fuente
                                     REFERENCES gdd.atributo_fuente_oficial (id),
                   id_investigacion  bigint NOT NULL
                                     CONSTRAINT fk_afo_concepto_investigacion
                                     REFERENCES gdd.investigacion (id),
                   activo            bit NOT NULL CONSTRAINT df_afo_concepto_activo DEFAULT (1),
                   fecha_baja        date NULL,
                   fecha_carga       datetime2 NOT NULL CONSTRAINT df_afo_concepto_fecha_carga DEFAULT (SYSDATETIME())
               );');
        PRINT 'Creada gdd.atributo_fuente_oficial_concepto.';
    END

    IF NOT EXISTS (SELECT 1 FROM sys.indexes
                   WHERE object_id = OBJECT_ID('gdd.atributo_fuente_oficial_concepto')
                     AND name = 'uq_afo_concepto_activo')
    BEGIN
        EXEC(N'CREATE UNIQUE NONCLUSTERED INDEX uq_afo_concepto_activo
                   ON gdd.atributo_fuente_oficial_concepto (id_fuente_oficial, id_investigacion)
                   WHERE activo = 1;');
        PRINT 'Creado uq_afo_concepto_activo.';
    END

    IF NOT EXISTS (SELECT 1 FROM sys.indexes
                   WHERE object_id = OBJECT_ID('gdd.atributo_fuente_oficial_concepto')
                     AND name = 'ix_afo_concepto_investigacion')
    BEGIN
        EXEC(N'CREATE NONCLUSTERED INDEX ix_afo_concepto_investigacion
                   ON gdd.atributo_fuente_oficial_concepto (id_investigacion, activo);');
        PRINT 'Creado ix_afo_concepto_investigacion.';
    END

    -- 2.4 Verificacion antes del COMMIT
    DECLARE @concepto int, @staging int, @tabla int, @fks int, @uq int, @ix int, @cat int, @cat_bkp int;

    SELECT @concepto = COUNT(*) FROM gdd.cat_clasificacion_investigacion WHERE nombre_clasificacion = 'Concepto';
    SELECT @cat = COUNT(*) FROM gdd.cat_clasificacion_investigacion;
    SELECT @cat_bkp = COUNT(*) FROM gdd.cat_clasificacion_investigacion_bkp_20261202;

    SELECT @staging = COUNT(*) FROM sys.columns
    WHERE object_id = OBJECT_ID('staging.metadata_tecnica_concepto')
      AND name IN ('codigo_dominio_atributo', 'formula_calculo', 'servidor_fuente_oficial',
                   'base_datos_fuente_oficial', 'tabla_fuente_oficial',
                   'nombre_campo_fuente_oficial', 'concepto', 'id_carga');

    SELECT @tabla = COUNT(*) FROM sys.columns
    WHERE object_id = OBJECT_ID('gdd.atributo_fuente_oficial_concepto')
      AND name IN ('id', 'id_fuente_oficial', 'id_investigacion', 'activo', 'fecha_baja', 'fecha_carga');

    SELECT @fks = COUNT(*) FROM sys.foreign_keys
    WHERE parent_object_id = OBJECT_ID('gdd.atributo_fuente_oficial_concepto')
      AND is_not_trusted = 0 AND is_disabled = 0
      AND referenced_object_id IN (OBJECT_ID('gdd.atributo_fuente_oficial'), OBJECT_ID('gdd.investigacion'));

    SELECT @uq = COUNT(*) FROM sys.indexes
    WHERE object_id = OBJECT_ID('gdd.atributo_fuente_oficial_concepto')
      AND name = 'uq_afo_concepto_activo' AND is_unique = 1 AND has_filter = 1;

    SELECT @ix = COUNT(*) FROM sys.indexes
    WHERE object_id = OBJECT_ID('gdd.atributo_fuente_oficial_concepto')
      AND name = 'ix_afo_concepto_investigacion';

    IF @concepto <> 1 OR @staging <> 8 OR @tabla <> 6 OR @fks <> 2 OR @uq <> 1 OR @ix <> 1
       OR @cat < @cat_bkp
    BEGIN
        DECLARE @msg nvarchar(400);
        SET @msg = N'Verificacion fallida (concepto=' + CAST(@concepto AS nvarchar(10))
                 + N'/1, staging=' + CAST(@staging AS nvarchar(10))
                 + N'/8, tabla=' + CAST(@tabla AS nvarchar(10))
                 + N'/6, fks=' + CAST(@fks AS nvarchar(10))
                 + N'/2, uq=' + CAST(@uq AS nvarchar(10))
                 + N'/1, ix=' + CAST(@ix AS nvarchar(10))
                 + N'/1, catalogo=' + CAST(@cat AS nvarchar(10)) + N' vs respaldo ' + CAST(@cat_bkp AS nvarchar(10))
                 + N'). Si un objeto ya existia con otra definicion, revisarlo a mano.';
        RAISERROR(@msg, 16, 1);
    END

    COMMIT TRANSACTION;
    PRINT 'OK: conceptos por fuente oficial aplicado y verificado.';
END TRY
BEGIN CATCH
    IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION;
    DECLARE @err nvarchar(2048);
    SET @err = N'Se revirtio el PASO 2 (no quedo nada a medias): ' + ERROR_MESSAGE();
    RAISERROR(@err, 16, 1);
END CATCH
GO

/* ---------- PASO 3: resultado (solo lectura) ------------------------------ */
SELECT id, nombre_clasificacion FROM gdd.cat_clasificacion_investigacion ORDER BY id;

SELECT OBJECT_ID('staging.metadata_tecnica_concepto', 'U')  AS staging_metadata_tecnica_concepto,
       OBJECT_ID('gdd.atributo_fuente_oficial_concepto', 'U') AS gdd_atributo_fuente_oficial_concepto;
GO
